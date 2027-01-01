"""Server storage against real services (P8.2): PostgreSQL metadata + S3-compatible blobs.

Needs the test services (deploy/test/compose.yaml) and AXIOM_TEST_DATABASE_URL plus the
AXIOM_TEST_S3_* variables (see tests/server_storage.py). The rest of the suite also runs on
these services in CI; this file covers what only exists there: moving a local workspace onto
server storage, several API instances sharing one database and bucket, and tampering with
objects in the bucket.
"""

from __future__ import annotations

import os
import threading
from dataclasses import replace
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from axiom_api.backup import create_backup, restore_backup
from axiom_api.main import create_app
from axiom_api.settings import Settings
from axiom_api.state import AppState
from axiom_engine.errors import EngineError
from axiom_runner.worker import Runner
from tests import server_storage
from tests.conftest import FIXTURES, TOKEN, drain
from tests.integration.test_api_workflows import _import, _project
from tests.integration.test_backup_restore import _populate, _snapshot, trust

pytestmark = [
    pytest.mark.services,
    pytest.mark.skipif(
        not (os.environ.get("AXIOM_TEST_DATABASE_URL") and os.environ.get("AXIOM_TEST_S3_BUCKET")),
        reason="needs PostgreSQL and S3 test services (AXIOM_TEST_DATABASE_URL, AXIOM_TEST_S3_*)",
    ),
]
V1 = "/api/v1"


def _local(tmp_path: Path, name: str) -> Settings:
    return Settings(
        home=tmp_path / name,
        allowed_hosts=("testserver",),
        service_token=TOKEN,
        duckdb_threads=2,
        job_isolation="inline",
    )


def _client(state: AppState) -> TestClient:
    return TestClient(
        create_app(state.settings, state), headers={"Authorization": f"Bearer {TOKEN}"}
    )


def test_local_workspace_moves_to_server_storage_and_back(tmp_path: Path) -> None:
    local = _local(tmp_path, "local")
    state = AppState.build(local)
    with _client(state) as c:
        ids = _populate(c, Runner(state))
        before = _snapshot(c, ids)
    state.engine.dispose()
    archive = tmp_path / "local.zip"
    create_backup(local, archive)

    server = server_storage.apply(_local(tmp_path, "server"), empty_database=True)
    assert server.database_url and server.object_store
    restore_backup(archive, server, public_keys=trust(local))
    sstate = AppState.build(server)
    try:
        # Every referenced blob is in the bucket, not only in the new (empty) cache.
        blobs = dict(sstate.store.remote.list_blobs()) if sstate.store.remote else {}
        assert len(blobs) == len(set(blobs)) >= 4
        with _client(sstate) as c:
            assert _snapshot(c, ids) == before
        with pytest.raises(EngineError) as err:  # never restore over existing metadata
            restore_backup(
                archive, replace(server, home=tmp_path / "again"), public_keys=trust(local)
            )
        assert err.value.code == "restore_target_not_empty"
        archive2 = tmp_path / "server.zip"
        create_backup(server, archive2)  # PostgreSQL + S3 back to a local workspace
    finally:
        sstate.engine.dispose()
    back = _local(tmp_path, "back")
    restore_backup(archive2, back, public_keys=trust(server))
    bstate = AppState.build(back)
    with _client(bstate) as c:
        assert _snapshot(c, ids) == before
    bstate.engine.dispose()


def test_two_instances_share_one_database_and_bucket(tmp_path: Path) -> None:
    first = server_storage.apply(_local(tmp_path, "one"))
    # A second API/runner host: same database and bucket, its own (empty) local cache.
    second = replace(first, home=tmp_path / "two")
    s1, s2 = AppState.build(first), AppState.build(second)
    try:
        with _client(s1) as c1, _client(s2) as c2:
            pid = _project(c1, "Shared")
            ds = _import(c1, Runner(s1), pid, FIXTURES / "orders.csv", "orders")
            version = ds["latest_version"]["id"]
            assert not (second.home / "blobs" / "sha256").exists() or not any(
                (second.home / "blobs" / "sha256").iterdir()
            )
            rows = c2.get(f"{V1}/dataset-versions/{version}/preview?limit=5").json()["rows"]
            assert len(rows) == 5  # served by instance two from the object store

            # Jobs queued on one instance run on the other.
            job = c2.post(f"{V1}/dataset-versions/{version}/profile-runs", json={}).json()
            assert drain(Runner(s1)) >= 1
            assert c2.get(f"{V1}/jobs/{job['id']}").json()["state"] == "succeeded"

            # Concurrent writes through both instances: exactly one project gets the name.
            codes: list[int] = []

            def create(client: TestClient) -> None:
                codes.append(client.post(f"{V1}/projects", json={"name": "Race"}).status_code)

            threads = [threading.Thread(target=create, args=(c,)) for c in (c1, c2) * 3]
            for t in threads:
                t.start()
            for t in threads:
                t.join()
            assert sorted(codes) == [201, 409, 409, 409, 409, 409]
    finally:
        s1.engine.dispose()
        s2.engine.dispose()


def test_object_tampered_in_the_bucket_is_refused(tmp_path: Path) -> None:
    settings = server_storage.apply(_local(tmp_path, "t"))
    state = AppState.build(settings)
    try:
        with _client(state) as c:
            pid = _project(c, "Tamper")
            ds = _import(c, Runner(state), pid, FIXTURES / "orders.csv", "orders")
            version = ds["latest_version"]["id"]
        # Replace one stored object with other bytes of the same size, keeping its metadata.
        client = server_storage.s3_client(settings)
        key = next(
            k
            for k, size in (
                (settings.s3_prefix + loc, size) for loc, size in state.store.remote.list_blobs()
            )  # type: ignore[union-attr]
            if size > 100
        )
        head = client.head_object(Bucket=settings.s3_bucket, Key=key)
        original = client.get_object(Bucket=settings.s3_bucket, Key=key)["Body"].read()
        forged = bytes([original[0] ^ 0xFF]) + original[1:]
        client.put_object(
            Bucket=settings.s3_bucket, Key=key, Body=forged, Metadata=head["Metadata"]
        )
        fresh = AppState.build(replace(settings, home=tmp_path / "fresh-cache"))
        try:
            locator = key[len(settings.s3_prefix) :]
            with pytest.raises(EngineError) as err:
                fresh.store.resolve(locator)
            assert err.value.code == "artifact_corrupt"
            assert not (fresh.settings.home / locator).exists()
        finally:
            fresh.engine.dispose()
        assert version
    finally:
        state.engine.dispose()


def test_wrong_object_store_credentials_stop_start_up(tmp_path: Path) -> None:
    settings = server_storage.apply(_local(tmp_path, "w"))
    wrong = replace(settings, s3_secret_access_key="not-the-secret-" + "x" * 20)
    with pytest.raises(EngineError) as err:
        AppState.build(wrong)
    assert err.value.code == "object_store_unavailable"
    assert "not-the-secret" not in err.value.message + str(err.value.details)
