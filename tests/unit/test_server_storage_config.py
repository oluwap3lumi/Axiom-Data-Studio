"""Server storage configuration (P8.2): validation, TLS for PostgreSQL, S3 adapter behaviour.

No services needed: the S3 adapter is driven through a stub client here; the same code runs
against a real S3-compatible server in tests/integration/test_server_storage.py.
"""

from __future__ import annotations

import hashlib
import ssl
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from axiom_api.objectstore import S3BlobRemote
from axiom_api.persistence import db
from axiom_api.settings import Settings
from axiom_engine.errors import EngineError
from axiom_engine.storage.local import LocalArtifactStore

SECRET = "s3-secret-value-that-must-not-leak"


def _settings(tmp_path: Path, **kw: Any) -> Settings:
    return replace(Settings(home=tmp_path), **kw)


@pytest.mark.parametrize(
    ("changes", "message"),
    [
        ({"database_url": "mysql://u:p@h/db"}, "postgresql://"),
        ({"s3_endpoint": "http://127.0.0.1:9000"}, "need AXIOM_S3_BUCKET"),
        ({"s3_bucket": "Bad_Bucket"}, "valid bucket"),
        ({"s3_bucket": "axiom", "s3_prefix": "../x/"}, "AXIOM_S3_PREFIX"),
        ({"s3_bucket": "axiom", "s3_endpoint": "http://storage.example.org"}, "https"),
        ({"s3_bucket": "axiom", "s3_endpoint": "https://h.example.org/path"}, "bare"),
        ({"s3_bucket": "axiom", "s3_access_key_id": "only-the-id"}, "both"),
        ({"s3_bucket": "axiom", "s3_sse": "aws:kms"}, "KMS"),
        # ADR-024
        ({"s3_bucket": "axiom", "s3_endpoint": "http://127.0.0.1:58333"}, "LOOPBACK_HTTP"),
        ({"s3_bucket": "axiom", "s3_sse": "AES256", "s3_kms_key_id": "k"}, "only with"),
        ({"s3_bucket": "axiom", "s3_sse": "aes256"}, "AES256, aws:kms or none"),
        ({"s3_bucket": "axiom", "s3_checks": "off"}, "auto or strict"),
        ({"s3_bucket": "axiom", "s3_versioning": "on"}, "off or required"),
        ({"s3_bucket": "axiom", "s3_orphan_grace_days": 0}, "GRACE_DAYS"),
        ({"s3_bucket": "axiom", "auth_mode": "oidc"}, "needs AXIOM_S3_SSE"),
    ],
)
def test_unsafe_or_incomplete_storage_settings_are_refused(
    tmp_path: Path, changes: dict[str, Any], message: str
) -> None:
    with pytest.raises(ValueError, match=message):
        _settings(tmp_path, **changes).validated()


def test_valid_storage_settings_pass(tmp_path: Path) -> None:
    ok = _settings(
        tmp_path,
        database_url="postgresql://axiom:pw@db.example.org:5432/axiom",
        s3_bucket="axiom-artifacts",
        s3_prefix="prod/",
        s3_endpoint="https://storage.example.org",
        s3_access_key_id="id",
        s3_secret_access_key=SECRET,
        s3_sse="AES256",
    ).validated()
    assert ok.object_store
    assert SECRET not in repr(ok) and "pw@" not in repr(ok)
    loopback = _settings(
        tmp_path,
        s3_bucket="axiom",
        s3_endpoint="http://127.0.0.1:58333",
        s3_allow_loopback_http=True,
    )
    assert loopback.validated().object_store


def _capture_engine(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    seen: dict[str, Any] = {}
    real = db.create_engine

    def fake(url: Any, **kw: Any) -> Any:
        seen.update(kw)
        return real("sqlite://")  # never connects to the address under test

    monkeypatch.setattr(db, "create_engine", fake)
    return seen


def test_remote_postgres_requires_verified_tls(monkeypatch: pytest.MonkeyPatch) -> None:
    seen = _capture_engine(monkeypatch)
    db.make_postgres_engine("postgresql://axiom:pw@db.example.org/axiom")
    context = seen["connect_args"]["ssl_context"]
    assert isinstance(context, ssl.SSLContext)
    assert context.verify_mode == ssl.CERT_REQUIRED and context.check_hostname
    assert context.minimum_version >= ssl.TLSVersion.TLSv1_2


def test_loopback_postgres_uses_tls_unless_plaintext_is_allowed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """ADR-023: loopback is no longer exempt by default; plaintext needs the explicit switch."""
    seen = _capture_engine(monkeypatch)
    db.make_postgres_engine("postgresql://axiom:pw@127.0.0.1:55432/axiom")
    assert isinstance(seen["connect_args"]["ssl_context"], ssl.SSLContext)
    seen.clear()
    db.make_postgres_engine(
        "postgresql://axiom:pw@127.0.0.1:55432/axiom",
        db.PgOptions(allow_loopback_plaintext=True),
    )
    assert seen["connect_args"]["ssl_context"] is False  # pg8000: None would mean "prefer"


def test_postgres_url_options_are_refused() -> None:
    with pytest.raises(ValueError, match="query options"):
        db.make_postgres_engine("postgresql://u:p@db.example.org/x?sslmode=disable")


class _NotFoundError(Exception):
    response = {"Error": {"Code": "404"}}


class _DeniedError(Exception):
    response = {"Error": {"Code": "AccessDenied", "Message": SECRET}}


class StubS3:
    """Enough of the boto3 S3 client for the adapter, keeping objects in memory."""

    def __init__(self, *, sse_reply: str | None = None) -> None:
        self.objects: dict[str, tuple[bytes, dict[str, str]]] = {}
        self.sse_reply = sse_reply
        self.put_args: list[dict[str, Any]] = []
        self.fail: Exception | None = None

    def head_object(self, Bucket: str, Key: str) -> dict[str, Any]:  # noqa: N803
        if self.fail:
            raise self.fail
        if Key not in self.objects:
            from botocore.exceptions import ClientError

            raise ClientError({"Error": {"Code": "404"}}, "HeadObject")
        body, meta = self.objects[Key]
        return {"ContentLength": len(body), "Metadata": meta}

    def put_object(self, **kw: Any) -> dict[str, Any]:
        if self.fail:
            raise self.fail
        self.put_args.append({k: v for k, v in kw.items() if k != "Body"})
        self.objects[kw["Key"]] = (kw["Body"].read(), kw["Metadata"])
        return {"ServerSideEncryption": self.sse_reply} if self.sse_reply else {}

    def get_object(self, Bucket: str, Key: str) -> dict[str, Any]:  # noqa: N803
        if Key not in self.objects:
            raise _NotFoundError()
        data = self.objects[Key][0]

        class Body:
            def iter_chunks(self, size: int) -> Any:
                yield data

        return {"Body": Body()}


def _store(tmp_path: Path, client: StubS3, **kw: Any) -> LocalArtifactStore:
    settings = _settings(tmp_path, s3_bucket="axiom", s3_prefix="p/", **kw)
    return LocalArtifactStore(tmp_path / "home", S3BlobRemote(settings, client=client))


def _commit(store: LocalArtifactStore, data: bytes) -> str:
    staging = store.new_staging_dir()
    (staging / "f").write_bytes(data)
    blob = store.commit_file(staging / "f")
    store.remove_staging_dir(staging)
    return blob.locator


def _drop_cache(store: LocalArtifactStore, locator: str) -> None:
    path = store.root / locator
    path.chmod(0o600)
    path.unlink()


def test_commit_uploads_with_checksum_and_resolve_downloads(tmp_path: Path) -> None:
    client = StubS3()
    store = _store(tmp_path, client)
    data = b"a,b\n1,2\n"
    locator = _commit(store, data)
    digest = hashlib.sha256(data).hexdigest()
    assert client.objects["p/" + locator][1] == {"sha256": digest}
    assert client.put_args[0]["ChecksumSHA256"]  # the server checks the upload too
    _commit(store, data)  # idempotent: already stored, no second upload
    assert len(client.put_args) == 1
    _drop_cache(store, locator)
    assert store.resolve(locator).read_bytes() == data


def test_tampered_or_mismatched_objects_are_refused(tmp_path: Path) -> None:
    client = StubS3()
    store = _store(tmp_path, client)
    locator = _commit(store, b"original")
    _drop_cache(store, locator)
    meta = client.objects["p/" + locator][1]
    client.objects["p/" + locator] = (b"tampered", meta)
    with pytest.raises(EngineError) as err:
        store.resolve(locator)
    assert err.value.code == "artifact_corrupt"
    assert not (store.root / locator).exists()  # nothing unverified enters the cache
    # Upload-time HEAD check (size + recorded sha256); content itself is checked on download.
    client.objects["p/" + locator] = (b"other size", meta)
    with pytest.raises(EngineError) as err:
        _commit(store, b"original")
    assert err.value.code == "artifact_corrupt"


def test_requested_encryption_must_be_confirmed(tmp_path: Path) -> None:
    confirmed = StubS3(sse_reply="AES256")
    _commit(_store(tmp_path / "a", confirmed, s3_sse="AES256"), b"x")
    assert confirmed.put_args[0]["ServerSideEncryption"] == "AES256"
    kms = StubS3(sse_reply="aws:kms")
    _commit(_store(tmp_path / "k", kms, s3_sse="aws:kms", s3_kms_key_id="key-1"), b"x")
    assert kms.put_args[0]["SSEKMSKeyId"] == "key-1"
    with pytest.raises(EngineError) as err:
        _commit(_store(tmp_path / "b", StubS3(), s3_sse="AES256"), b"x")
    assert err.value.code == "object_store_unencrypted"


def test_object_store_errors_are_safe(tmp_path: Path) -> None:
    client = StubS3()
    client.fail = _DeniedError()
    store = _store(tmp_path, client)
    with pytest.raises(EngineError) as err:
        _commit(store, b"x")
    assert err.value.code == "object_store_unavailable"
    assert SECRET not in str(err.value.message) + str(err.value.details)
    assert err.value.details["reason"] == "AccessDenied"
