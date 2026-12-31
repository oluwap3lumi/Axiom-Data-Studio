"""ADR-024: object storage hardening, without services.

Bucket checks, encryption at rest, reuse and refresh of stored content, deletion of
unreferenced content (including its races), and what reaches logs. The same code runs against
SeaweedFS in tests/integration/test_object_storage_hardening.py.
"""

from __future__ import annotations

import base64
import datetime as dt
import logging
from dataclasses import replace
from pathlib import Path
from typing import Any, cast

import pytest

from axiom_api import objectstore
from axiom_api.objectstore import S3BlobRemote, StoredObject, quiet_sdk_loggers
from axiom_api.services import storage_gc
from axiom_api.settings import Settings
from axiom_engine.errors import EngineError
from axiom_engine.storage.local import LocalArtifactStore

REPO = Path(__file__).resolve().parents[2]
SECRET = "credential-or-url-that-must-not-leak"
NOW = dt.datetime(2026, 12, 31, tzinfo=dt.UTC)


class _ProviderError(Exception):
    def __init__(self, code: str) -> None:
        super().__init__(f"{code}: {SECRET}")
        self.response = {"Error": {"Code": code, "Message": SECRET}}


class Fake:
    """A boto3 S3 client whose answers are given per operation: a dict, or an error code."""

    def __init__(self, **answers: Any) -> None:
        self.answers = answers
        self.calls: list[tuple[str, dict[str, Any]]] = []

    def __getattr__(self, op: str) -> Any:
        def call(**kw: Any) -> Any:
            self.calls.append((op, kw))
            answer = self.answers.get(op, "NotImplemented")
            if isinstance(answer, str):
                raise _ProviderError(answer)
            return answer(**kw) if callable(answer) else answer

        return call


PRIVATE = {
    "head_bucket": {},
    "list_objects_v2": {"Contents": [{"Key": "p/blobs/sha256/aa/" + "b" * 62}]},
    "get_bucket_acl": {"Grants": [{"Grantee": {"Type": "CanonicalUser", "ID": "owner"}}]},
    "get_bucket_policy_status": {"PolicyStatus": {"IsPublic": False}},
    "get_public_access_block": {
        "PublicAccessBlockConfiguration": {
            "BlockPublicAcls": True,
            "IgnorePublicAcls": True,
            "BlockPublicPolicy": True,
            "RestrictPublicBuckets": True,
        }
    },
    "get_bucket_ownership_controls": {
        "OwnershipControls": {"Rules": [{"ObjectOwnership": "BucketOwnerEnforced"}]}
    },
    "get_bucket_versioning": {"Status": "Enabled"},
    "get_bucket_encryption": {
        "ServerSideEncryptionConfiguration": {
            "Rules": [{"ApplyServerSideEncryptionByDefault": {"SSEAlgorithm": "AES256"}}]
        }
    },
    "get_object_lock_configuration": "ObjectLockConfigurationNotFoundError",
}
# What SeaweedFS 4.59 answered when probed (ADR-024): no bucket-level public access block,
# no policy status, no default-encryption configuration.
SEAWEED_LIKE = {
    **PRIVATE,
    "get_public_access_block": "NoSuchPublicAccessBlockConfiguration",
    "get_bucket_policy_status": "NotImplemented",
    "get_bucket_policy": "NoSuchBucketPolicy",
    "get_bucket_encryption": "ServerSideEncryptionConfigurationNotFoundError",
}
ANON_DENIED = {"list_objects_v2": "AccessDenied", "head_object": "403"}


def _settings(tmp_path: Path, **kw: Any) -> Settings:
    base = {"s3_bucket": "axiom", "s3_prefix": "p/", "s3_sse": "AES256"}
    return replace(Settings(home=tmp_path), **{**base, **kw})


def _remote(tmp_path: Path, answers: dict[str, Any], anon: dict[str, Any] | None = None, **kw: Any):
    client, anonymous = Fake(**answers), Fake(**(ANON_DENIED if anon is None else anon))
    return S3BlobRemote(_settings(tmp_path, **kw), client=client, anonymous=anonymous), client


def _status(checks: list[Any]) -> dict[str, str]:
    return {c.name: c.status for c in checks}


# -- bucket checks ---------------------------------------------------------------------------
def test_a_private_bucket_passes_strict_checks(tmp_path: Path) -> None:
    remote, _ = _remote(tmp_path, PRIVATE, s3_checks="strict", s3_versioning="required")
    status = _status(remote.verify_bucket())
    assert status["anonymous_list"] == status["anonymous_read"] == "ok"
    assert status["acl"] == status["policy"] == status["public_access_block"] == "ok"
    assert status["versioning"] == status["encryption"] == "ok"
    assert status["transport"] == "ok"


@pytest.mark.parametrize(
    ("answers", "anon", "check"),
    [
        (PRIVATE, {"list_objects_v2": {"Contents": []}, "head_object": "403"}, "anonymous_list"),
        (PRIVATE, {"list_objects_v2": "AccessDenied", "head_object": {}}, "anonymous_read"),
        (
            {
                **PRIVATE,
                "get_bucket_acl": {
                    "Grants": [
                        {
                            "Grantee": {"URI": "http://acs.amazonaws.com/groups/global/AllUsers"},
                            "Permission": "READ",
                        }
                    ]
                },
            },
            ANON_DENIED,
            "acl",
        ),
        (
            {**PRIVATE, "get_bucket_policy_status": {"PolicyStatus": {"IsPublic": True}}},
            ANON_DENIED,
            "policy",
        ),
    ],
)
def test_public_exposure_refuses_start_up_even_in_auto_mode(
    tmp_path: Path, answers: dict[str, Any], anon: dict[str, Any], check: str
) -> None:
    remote, _ = _remote(tmp_path, answers, anon)
    with pytest.raises(EngineError) as err:
        remote.verify_bucket()
    assert err.value.code == "object_store_unsafe"
    assert check in err.value.message
    assert SECRET not in err.value.message + str(err.value.details)


def test_what_a_provider_cannot_report_is_unverified_not_safe(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    remote, _ = _remote(tmp_path, SEAWEED_LIKE)
    with caplog.at_level(logging.WARNING, logger="axiom.objectstore"):
        status = _status(remote.verify_bucket())  # auto: starts, with a warning
    assert status["public_access_block"] == "unverified"
    assert status["policy"] == "ok"  # no policy at all is not a public policy
    assert status["encryption"] == "ok"  # every upload requests and checks AES256 itself
    assert "public_access_block" in caplog.text
    strict, _ = _remote(tmp_path, SEAWEED_LIKE, s3_checks="strict")
    with pytest.raises(EngineError) as err:
        strict.verify_bucket()
    assert "public_access_block" in err.value.message


@pytest.mark.parametrize(
    ("statement", "expected"),
    [
        ({"Effect": "Allow", "Principal": "*", "Action": "s3:GetObject"}, "unsafe"),
        ({"Effect": "Allow", "Principal": {"AWS": ["*"]}, "Action": "s3:*"}, "unsafe"),
        ({"Effect": "Deny", "Principal": "*", "Action": "s3:*"}, "unverified"),
        (
            {
                "Effect": "Allow",
                "Principal": "*",
                "Action": "s3:GetObject",
                "Condition": {"IpAddress": {"aws:SourceIp": "10.0.0.0/8"}},
            },
            "unverified",
        ),
    ],
)
def test_a_policy_without_a_status_api_is_read(
    tmp_path: Path, statement: dict[str, Any], expected: str
) -> None:
    import json

    policy = {"Policy": json.dumps({"Statement": [statement]})}
    remote, _ = _remote(tmp_path, {**SEAWEED_LIKE, "get_bucket_policy": policy})
    assert _status(remote.inspect_bucket())["policy"] == expected


def test_unencrypted_mode_without_bucket_default_is_unverified(tmp_path: Path) -> None:
    remote, _ = _remote(tmp_path, SEAWEED_LIKE, s3_sse="none")
    assert _status(remote.inspect_bucket())["encryption"] == "unverified"
    remote, _ = _remote(tmp_path, PRIVATE, s3_sse="none")
    assert _status(remote.inspect_bucket())["encryption"] == "ok"  # bucket default AES256


@pytest.mark.parametrize("answer", [{"Status": "Suspended"}, {}, "AccessDenied"])
def test_required_versioning_must_be_enabled(tmp_path: Path, answer: Any) -> None:
    remote, _ = _remote(
        tmp_path, {**PRIVATE, "get_bucket_versioning": answer}, s3_versioning="required"
    )
    with pytest.raises(EngineError) as err:
        remote.verify_bucket()
    assert "versioning" in err.value.message
    optional, _ = _remote(tmp_path, {**PRIVATE, "get_bucket_versioning": answer})
    optional.verify_bucket()  # versioning off by default: reported, not required


def test_plain_http_is_unsafe_except_on_loopback(tmp_path: Path) -> None:
    remote, _ = _remote(tmp_path, PRIVATE, s3_endpoint="http://storage.example.org")
    assert _status(remote.inspect_bucket())["transport"] == "unsafe"
    remote, _ = _remote(tmp_path, PRIVATE, s3_endpoint="http://127.0.0.1:58333", auth_mode="oidc")
    assert _status(remote.inspect_bucket())["transport"] == "unverified"  # tests only


def test_other_buckets_must_refuse_the_credentials(tmp_path: Path) -> None:
    remote, _ = _remote(tmp_path, {"list_objects_v2": "AccessDenied"})
    assert remote.can_reach("someone-elses-bucket") == "denied"
    remote, _ = _remote(tmp_path, {"list_objects_v2": {"Contents": []}})
    assert remote.can_reach("someone-elses-bucket") == "allowed"


# -- uploads, reuse and encryption -----------------------------------------------------------
class Objects:
    """An in-memory bucket with LastModified, encryption and an optional KMS key."""

    def __init__(self, *, sse: str | None = "AES256", kms_key: str | None = None) -> None:
        self.items: dict[str, dict[str, Any]] = {}
        self.sse, self.kms_key, self.puts = sse, kms_key, 0

    def head_object(self, Key: str, **_: Any) -> dict[str, Any]:  # noqa: N803
        if Key not in self.items:
            raise _ProviderError("404")
        return dict(self.items[Key])

    def put_object(self, Key: str, Body: Any, Metadata: dict[str, str], **kw: Any) -> Any:  # noqa: N803
        self.puts += 1
        assert "ACL" not in kw  # never: objects stay private to the bucket owner
        assert base64.b64decode(kw["ChecksumSHA256"]).hex() == Metadata["sha256"]
        item = {
            "ContentLength": len(Body.read()),
            "Metadata": Metadata,
            "LastModified": dt.datetime.now(dt.UTC),
        }
        if self.sse:
            item["ServerSideEncryption"] = self.sse
        if self.kms_key:
            item["SSEKMSKeyId"] = self.kms_key
        self.items[Key] = item
        return {k: v for k, v in item.items() if k in ("ServerSideEncryption", "SSEKMSKeyId")}


def _store(tmp_path: Path, bucket: Objects, **kw: Any) -> LocalArtifactStore:
    remote = S3BlobRemote(_settings(tmp_path, **kw), client=bucket, anonymous=Fake())
    return LocalArtifactStore(tmp_path / "home", remote)


def _commit(store: LocalArtifactStore, data: bytes) -> str:
    staging = store.new_staging_dir()
    (staging / "f").write_bytes(data)
    locator = store.commit_file(staging / "f").locator
    store.remove_staging_dir(staging)
    return locator


def test_unencrypted_existing_content_is_uploaded_again(tmp_path: Path) -> None:
    bucket = Objects(sse=None)
    plain = _store(tmp_path / "a", bucket, s3_sse="none")
    _commit(plain, b"x")  # stored before encryption was configured
    bucket.sse = "AES256"
    _commit(_store(tmp_path / "b", bucket), b"x")
    assert bucket.puts == 2  # reused content must be encrypted as configured
    _commit(_store(tmp_path / "c", bucket), b"x")
    assert bucket.puts == 2  # now it is: reused


def test_old_content_is_uploaded_again_so_it_never_looks_unreferenced(tmp_path: Path) -> None:
    bucket = Objects()
    locator = _commit(_store(tmp_path / "a", bucket, s3_orphan_grace_days=30), b"x")
    key = "p/" + locator
    bucket.items[key]["LastModified"] = dt.datetime.now(dt.UTC) - dt.timedelta(days=14)
    _commit(_store(tmp_path / "b", bucket, s3_orphan_grace_days=30), b"x")
    assert bucket.puts == 1  # younger than half the grace period: reused
    bucket.items[key]["LastModified"] = dt.datetime.now(dt.UTC) - dt.timedelta(days=16)
    _commit(_store(tmp_path / "c", bucket, s3_orphan_grace_days=30), b"x")
    assert bucket.puts == 2  # older: uploaded again, with a fresh timestamp


def test_kms_uploads_must_use_the_configured_key(tmp_path: Path) -> None:
    arn = "arn:aws:kms:eu-west-1:111122223333:key/axiom"
    ok = Objects(sse="aws:kms", kms_key=arn)
    _commit(_store(tmp_path / "a", ok, s3_sse="aws:kms", s3_kms_key_id=arn), b"x")
    wrong = Objects(sse="aws:kms", kms_key="arn:aws:kms:eu-west-1:111122223333:key/other")
    with pytest.raises(EngineError) as err:
        _commit(_store(tmp_path / "b", wrong, s3_sse="aws:kms", s3_kms_key_id=arn), b"x")
    assert err.value.code == "object_store_unencrypted"
    alias = Objects(sse="aws:kms", kms_key=arn)  # an alias cannot be compared with an ARN
    _commit(_store(tmp_path / "c", alias, s3_sse="aws:kms", s3_kms_key_id="alias/axiom"), b"x")


def test_failed_upload_leaves_nothing_in_the_cache(tmp_path: Path) -> None:
    bucket = Objects()
    store = _store(tmp_path, bucket)

    def fail(**_: Any) -> Any:
        raise _ProviderError("SlowDown")

    bucket.put_object = fail  # type: ignore[method-assign]
    with pytest.raises(EngineError) as err:
        _commit(store, b"interrupted")
    assert err.value.code == "object_store_unavailable"
    assert not [p for p in (store.root / "blobs").rglob("*") if p.is_file()]


def test_content_over_the_single_upload_limit_is_refused_before_sending(tmp_path: Path) -> None:
    bucket = Objects()
    remote = S3BlobRemote(_settings(tmp_path), client=bucket, anonymous=Fake())
    src = tmp_path / "f"
    src.write_bytes(b"x")
    with pytest.raises(EngineError) as err:
        remote.put("blobs/sha256/00/" + "0" * 62, src, "0" * 64, objectstore.MAX_PUT_BYTES + 1)
    assert err.value.code == "object_too_large" and bucket.puts == 0


# -- deleting unreferenced content -----------------------------------------------------------
class FakeRemote:
    """Duck-typed S3BlobRemote for the deletion logic, with hooks for races."""

    def __init__(self, tmp_path: Path, *, versioned: bool = True, grace: int = 30) -> None:
        self.settings = _settings(tmp_path, s3_orphan_grace_days=grace)
        self.versioned = versioned
        self.stored: dict[str, StoredObject] = {}
        self.deleted: list[str] = []
        self.undeleted: list[str] = []
        self.on_delete: Any = None
        self.newer: list[str] = []
        self.fail_delete: str | None = None

    def add(self, locator: str, days_old: float, size: int = 10) -> None:
        self.stored[locator] = StoredObject(
            locator, size, NOW - dt.timedelta(days=days_old), "v1" if self.versioned else None
        )

    def versioning_enabled(self) -> bool:
        return self.versioned

    def objects(self) -> Any:
        return iter(list(self.stored.values()))

    def stat(self, locator: str) -> StoredObject | None:
        return self.stored.get(locator)

    def delete(self, locator: str) -> str | None:
        if self.fail_delete:
            raise EngineError("object_store_unavailable", "refused", {"reason": self.fail_delete})
        self.deleted.append(locator)
        self.stored.pop(locator, None)
        if self.on_delete:
            self.on_delete(locator)
        return "marker-1" if self.versioned else None

    def undelete(self, locator: str, marker: str) -> None:
        self.undeleted.append(locator)

    def other_versions(self, locator: str, version_id: str) -> list[str]:
        return self.newer


@pytest.fixture
def refs(monkeypatch: pytest.MonkeyPatch) -> set[str]:
    referenced: set[str] = set()
    monkeypatch.setattr(storage_gc, "_all_referenced", lambda f: set(referenced))
    monkeypatch.setattr(storage_gc, "_referenced", lambda f, loc: loc in referenced)
    return referenced


def _gc(remote: FakeRemote, *, days: int = 30, confirm: bool = True) -> storage_gc.GcReport:
    return storage_gc.delete_orphans(
        cast(Any, None), cast(Any, remote), older_than_days=days, confirm=confirm, now=NOW
    )


def test_dry_run_reports_and_deletes_nothing(tmp_path: Path, refs: set[str]) -> None:
    remote = FakeRemote(tmp_path)
    remote.add("blobs/old", 40)
    report = _gc(remote, confirm=False)
    assert (report.candidates, report.deleted, remote.deleted) == (1, 0, [])


def test_only_old_unreferenced_content_is_deleted(tmp_path: Path, refs: set[str]) -> None:
    remote = FakeRemote(tmp_path)
    remote.add("blobs/old-orphan", 40, size=7)
    remote.add("blobs/young-orphan", 5)  # maybe an import whose metadata is not written yet
    remote.add("blobs/old-referenced", 400)
    refs.add("blobs/old-referenced")
    report = _gc(remote)
    assert remote.deleted == ["blobs/old-orphan"]
    assert (report.candidates, report.deleted, report.deleted_bytes) == (1, 1, 7)


def test_the_grace_period_cannot_be_shortened(tmp_path: Path, refs: set[str]) -> None:
    with pytest.raises(EngineError) as err:
        _gc(FakeRemote(tmp_path, grace=30), days=7)
    assert err.value.code == "invalid_request"


def test_content_referenced_or_refreshed_before_its_turn_is_skipped(
    tmp_path: Path, refs: set[str]
) -> None:
    remote = FakeRemote(tmp_path)
    remote.add("blobs/a", 40)
    remote.add("blobs/b", 40)
    listed = list(remote.stored.values())

    def objects() -> Any:
        yield from listed
        refs.add("blobs/a")  # an import committed blobs/a after the listing
        remote.stored["blobs/b"] = replace(listed[1], last_modified=NOW)  # b uploaded again

    remote.objects = objects  # type: ignore[method-assign]
    report = _gc(remote)
    assert remote.deleted == [] and report.skipped == 2


def test_versioned_delete_is_undone_if_the_content_became_referenced(
    tmp_path: Path, refs: set[str]
) -> None:
    remote = FakeRemote(tmp_path)
    remote.add("blobs/a", 40)
    remote.on_delete = refs.add  # referenced by an import while being deleted
    report = _gc(remote)
    assert remote.undeleted == ["blobs/a"]
    assert (report.deleted, report.restored, report.lost) == (0, 1, [])


def test_versioned_delete_is_undone_if_the_content_was_uploaded_again(
    tmp_path: Path, refs: set[str]
) -> None:
    remote = FakeRemote(tmp_path)
    remote.add("blobs/a", 40)
    remote.newer = ["v2"]  # an upload landed between the check and the delete
    report = _gc(remote)
    assert remote.undeleted == ["blobs/a"] and report.restored == 1


def test_unversioned_delete_that_loses_live_content_is_reported(
    tmp_path: Path, refs: set[str]
) -> None:
    remote = FakeRemote(tmp_path, versioned=False)
    remote.add("blobs/a", 40)
    remote.on_delete = refs.add
    report = _gc(remote)
    assert report.lost == ["blobs/a"]  # cannot be undone: the command exits 1


def test_failed_deletions_are_counted_by_reason(tmp_path: Path, refs: set[str]) -> None:
    remote = FakeRemote(tmp_path)
    remote.add("blobs/a", 40)
    remote.add("blobs/b", 40)
    remote.fail_delete = "AccessDenied"  # e.g. credentials without s3:DeleteObject
    report = _gc(remote)
    assert report.failed == 2 and report.failure_reasons == {"AccessDenied": 2}


# -- logs, errors and URLs -------------------------------------------------------------------
def test_errors_and_logs_carry_only_the_error_code(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    remote, _ = _remote(tmp_path, {"head_object": "AccessDenied", "head_bucket": "AccessDenied"})
    with caplog.at_level(logging.DEBUG):
        for call in (remote.check, lambda: remote.has("blobs/x", "0" * 64, 1)):
            with pytest.raises(EngineError) as err:
                call()
            assert SECRET not in err.value.message + str(err.value.details)
    assert SECRET not in caplog.text


@pytest.mark.parametrize("level", [logging.NOTSET, logging.DEBUG, logging.INFO])
def test_sdk_request_logging_is_held_at_warning(level: int) -> None:
    for name in objectstore.SDK_LOGGERS:
        logging.getLogger(name).setLevel(level)
    quiet_sdk_loggers()
    assert all(logging.getLogger(n).level == logging.WARNING for n in objectstore.SDK_LOGGERS)


def test_axiom_never_issues_presigned_urls() -> None:
    """Every object is read and written by Axiom's own processes; browsers download through
    the API, which checks project membership and audits each download (ADR-024)."""
    found = [
        p.relative_to(REPO).as_posix()
        for root in ("apps", "packages")
        for p in (REPO / root).rglob("*.py")
        if "generate_presigned" in p.read_text(encoding="utf-8")
        or "presigned_post" in p.read_text(encoding="utf-8")
    ]
    assert found == []
