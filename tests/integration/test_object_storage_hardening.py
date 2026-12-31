"""ADR-024 against a real S3-compatible server (SeaweedFS, deploy/test/compose.yaml).

Needs the AXIOM_TEST_S3_* variables (tests/server_storage.py); with AXIOM_TEST_DATABASE_URL
too, metadata is on PostgreSQL. Covers what a stub cannot show: the server really encrypts
and versions, refuses anonymous requests, refuses a scoped identity outside its bucket, and
deletes and restores (delete markers) as the deletion command expects.
"""

from __future__ import annotations

import datetime as dt
import os
import uuid
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from axiom_api.main import create_app
from axiom_api.objectstore import S3BlobRemote
from axiom_api.services import storage_gc
from axiom_api.settings import Settings
from axiom_api.state import AppState
from axiom_engine.errors import EngineError
from axiom_runner.worker import Runner
from tests import server_storage
from tests.conftest import FIXTURES, TOKEN
from tests.integration.test_api_workflows import _import, _project

pytestmark = [
    pytest.mark.services,
    pytest.mark.skipif(
        not os.environ.get("AXIOM_TEST_S3_BUCKET"),
        reason="needs the S3 test service (AXIOM_TEST_S3_*)",
    ),
]
V1 = "/api/v1"
# The bucket-scoped identity in deploy/test/seaweedfs/s3.json (test-only values).
SCOPED = {
    "s3_access_key_id": "axiom-test-scoped",
    "s3_secret_access_key": "axiom-test-only-scoped-secret",
}
ORDER_TYPES = {"order_id": "string", "amount": "decimal"}


def _local(tmp_path: Path) -> Settings:
    return Settings(
        home=tmp_path / "home",
        allowed_hosts=("testserver",),
        service_token=TOKEN,
        duckdb_threads=2,
        job_isolation="inline",
    )


@pytest.fixture
def s3(tmp_path: Path) -> Settings:
    settings = server_storage.apply(_local(tmp_path))
    assert settings.object_store and settings.s3_sse
    return settings


def _put(remote: S3BlobRemote, tmp_path: Path, data: bytes) -> str:
    import hashlib

    digest = hashlib.sha256(data).hexdigest()
    locator = f"blobs/sha256/{digest[:2]}/{digest[2:]}"
    src = tmp_path / f"{digest[:8]}.bin"
    src.write_bytes(data)
    remote.put(locator, src, digest, len(data))
    return locator


def test_objects_are_encrypted_at_rest_and_checked_on_upload(s3: Settings, tmp_path: Path) -> None:
    remote = S3BlobRemote(s3)
    locator = _put(remote, tmp_path, b"encrypted at rest\n")
    head = remote._client.head_object(Bucket=s3.s3_bucket, Key=s3.s3_prefix + locator)
    assert head["ServerSideEncryption"] == s3.s3_sse == "AES256"
    with pytest.raises(EngineError) as err:  # content that does not match its checksum
        src = tmp_path / "x.bin"
        src.write_bytes(b"not what the checksum says")
        remote.put("blobs/sha256/00/" + "0" * 62, src, "0" * 64, src.stat().st_size)
    assert err.value.code == "object_store_unavailable"
    assert err.value.details["reason"] in (
        "BadDigest",
        "XAmzContentSHA256Mismatch",
        "InvalidDigest",
    )


def test_bucket_checks_on_a_real_provider(s3: Settings, tmp_path: Path) -> None:
    remote = S3BlobRemote(s3)
    _put(remote, tmp_path, b"something for the anonymous read probe\n")
    status = {c.name: c.status for c in remote.verify_bucket()}  # auto: starts
    assert status["anonymous_list"] == "ok" and status["anonymous_read"] == "ok"
    assert status["acl"] == "ok" and status["versioning"] == "ok"
    # SeaweedFS has no bucket-level public access block: unverified, so strict refuses.
    assert status["public_access_block"] == "unverified"
    with pytest.raises(EngineError) as err:
        S3BlobRemote(replace(s3, s3_checks="strict")).verify_bucket()
    assert err.value.code == "object_store_unsafe"


def test_required_versioning_refuses_an_unversioned_bucket(s3: Settings) -> None:
    other = f"axiom-unversioned-{uuid.uuid4().hex[:8]}"
    admin = server_storage.s3_client(s3)
    admin.create_bucket(Bucket=other)
    try:
        with pytest.raises(EngineError) as err:
            S3BlobRemote(replace(s3, s3_bucket=other)).verify_bucket()
        assert "versioning" in err.value.message
        S3BlobRemote(replace(s3, s3_bucket=other, s3_versioning="off")).verify_bucket()
    finally:
        admin.delete_bucket(Bucket=other)


def test_scoped_credentials_cannot_reach_other_buckets(s3: Settings, tmp_path: Path) -> None:
    other = f"axiom-unrelated-{uuid.uuid4().hex[:8]}"
    admin = server_storage.s3_client(s3)
    admin.create_bucket(Bucket=other)
    try:
        scoped = S3BlobRemote(replace(s3, **SCOPED))
        scoped.check()
        _put(scoped, tmp_path, b"the scoped identity may use its own bucket\n")
        assert scoped.can_reach(other) == "denied"
        with pytest.raises(EngineError) as err:
            S3BlobRemote(replace(s3, s3_bucket=other, **SCOPED)).check()
        assert err.value.details["reason"] in ("AccessDenied", "403")
        assert S3BlobRemote(s3).can_reach(other) == "allowed"  # the admin identity is not scoped
    finally:
        admin.delete_bucket(Bucket=other)


def _workspace(s3: Settings) -> tuple[AppState, TestClient, str]:
    state = AppState.build(s3)
    client = TestClient(create_app(s3, state), headers={"Authorization": f"Bearer {TOKEN}"})
    return state, client, _project(client, "GC")


def test_deleting_orphans_keeps_referenced_content_and_can_be_undone(
    s3: Settings, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    state, client, pid = _workspace(s3)
    try:
        with client:
            ds = _import(
                client, Runner(state), pid, FIXTURES / "orders.csv", "orders", types=ORDER_TYPES
            )
            art = ds["latest_version"]["normalized_artifact"]["id"]
            remote = state.store.remote
            assert isinstance(remote, S3BlobRemote)
            orphan = _put(remote, tmp_path, b"left behind by an interrupted import\n")
            revived = _put(remote, tmp_path, b"imported again while being deleted\n")
            reuploaded = _put(remote, tmp_path, b"uploaded again while being deleted\n")
            referenced = {o.locator for o in remote.objects()} - {orphan, revived, reuploaded}
            assert referenced  # the import's own content

            # Grace period: content just written is never a candidate.
            young = storage_gc.delete_orphans(
                state.sessions, remote, older_than_days=30, confirm=True
            )
            assert young.candidates == 0 and young.deleted == 0

            # 40 days later (the clock is moved, not the objects).
            later = dt.datetime.now(dt.UTC) + dt.timedelta(days=40)
            real_referenced = storage_gc._referenced
            real_delete = remote.delete

            def referenced_during_delete(factory: Any, locator: str) -> bool:
                return (locator == revived and revived in deleted) or real_referenced(
                    factory, locator
                )

            deleted: list[str] = []

            def delete(locator: str) -> str | None:
                marker = real_delete(locator)
                deleted.append(locator)
                if locator == reuploaded:  # a concurrent upload of the same content
                    _put(remote, tmp_path / "again", b"uploaded again while being deleted\n")
                return marker

            (tmp_path / "again").mkdir()
            monkeypatch.setattr(storage_gc, "_referenced", referenced_during_delete)
            monkeypatch.setattr(remote, "delete", delete)
            dry = storage_gc.delete_orphans(
                state.sessions, remote, older_than_days=30, confirm=False, now=later
            )
            assert dry.candidates == 3 and deleted == []
            report = storage_gc.delete_orphans(
                state.sessions, remote, older_than_days=30, confirm=True, now=later
            )
            assert report.versioned and report.failed == 0 and report.lost == []
            assert (report.deleted, report.restored) == (1, 2)
            assert remote.stat(orphan) is None
            assert remote.stat(revived) is not None and remote.stat(reuploaded) is not None
            assert all(remote.stat(loc) is not None for loc in referenced)
            # The deleted version is kept by the versioned bucket (until lifecycle expiry).
            versions = remote._client.list_object_versions(
                Bucket=s3.s3_bucket, Prefix=s3.s3_prefix + orphan
            )
            assert versions.get("Versions") and versions.get("DeleteMarkers")
            # The dataset is untouched: its content still downloads, from the bucket.
            for path in state.store.root.joinpath("blobs").rglob("*"):
                if path.is_file():
                    path.chmod(0o600)
                    path.unlink()
            assert client.get(f"{V1}/artifacts/{art}/download").status_code == 200
    finally:
        state.engine.dispose()
