"""ADR-028: off-site copies of encrypted backups (``axiom-admin backup-push|pull|list``).

The off-site target is a *separate* S3 bucket (``AXIOM_BACKUP_S3_*``): another region or
provider, with its own credentials. Those credentials need put, get, head and list only; they
should not be able to delete. With ``AXIOM_BACKUP_S3_LOCK_MODE`` and ``..._LOCK_DAYS`` every
copy is written under S3 Object Lock, so nobody (COMPLIANCE) or only a specially privileged
role (GOVERNANCE) can delete or overwrite it before its retention date.

Rules, all fail-closed:

* only encrypted archives leave the host (``offsite_unencrypted``);
* the bucket must have versioning on, and Object Lock on when a lock is configured;
* an existing copy is never replaced (``offsite_exists``);
* after upload the stored size, sha256 metadata, encryption and lock are read back and
  compared; a pull re-hashes the download against them before publishing it locally.
"""

from __future__ import annotations

import datetime as dt
import re
from dataclasses import replace
from pathlib import Path
from typing import Any

from axiom_api import backup_crypto
from axiom_api.backup import ARCHIVE_NAME_RE, publish, signature_path
from axiom_api.objectstore import S3BlobRemote, _code, quiet_sdk_loggers
from axiom_api.settings import Settings
from axiom_engine.errors import EngineError

_MISSING = ("404", "NoSuchKey", "NotFound")
_SIG_NAME_RE = re.compile(ARCHIVE_NAME_RE.pattern[:-1] + r"\.sig\.json$")
_PART = 64 * 1024 * 1024
_CHUNK = 1024 * 1024


def _unavailable(op: str, exc: Exception) -> EngineError:
    reason = _code(exc) or type(exc).__name__
    return EngineError(
        "offsite_unavailable", f"The off-site backup bucket refused or failed '{op}' ({reason})."
    )


class Offsite:
    """A write-once bucket: off-site backups (``kind="backup"``) or, through
    ``axiom_api.audit_external``, the external audit trail (``kind="audit"``, ADR-029)."""

    def __init__(self, settings: Settings, client: Any = None, *, kind: str = "backup") -> None:
        t = settings.s3_target(kind)
        if not t.bucket:
            raise EngineError(
                "offsite_not_configured", f"Set {t.env}_BUCKET (and its credentials)."
            )
        self.settings = settings
        self.target = t
        self.bucket = t.bucket
        self.prefix = t.prefix
        self.sse = "" if t.sse in ("", "none") else t.sse
        self.lock_mode = t.lock_mode
        self.lock_days = t.lock_days
        if client is None:
            quiet_sdk_loggers()
            client = S3BlobRemote._make_client(
                replace(
                    settings,
                    s3_endpoint=t.endpoint,
                    s3_region=t.region,
                    s3_access_key_id=t.access_key_id,
                    s3_secret_access_key=t.secret_access_key,
                    s3_ca_file=t.ca_file,
                )
            )
        self._client = client

    # -- bucket ------------------------------------------------------------------------------
    def check(self) -> dict[str, Any]:
        """The bucket answers; versioning and (if configured) Object Lock are on."""
        try:
            self._client.head_bucket(Bucket=self.bucket)
            versioning = self._client.get_bucket_versioning(Bucket=self.bucket).get("Status")
        except Exception as exc:
            raise _unavailable("check", exc) from exc
        try:
            lock = self._client.get_object_lock_configuration(Bucket=self.bucket).get(
                "ObjectLockConfiguration", {}
            )
        except Exception as exc:
            if _code(exc) not in ("ObjectLockConfigurationNotFoundError", *_MISSING):
                raise _unavailable("check", exc) from exc
            lock = {}
        problems = []
        if versioning != "Enabled":
            problems.append(f"versioning is not enabled on {self.bucket}")
        if self.lock_mode and lock.get("ObjectLockEnabled") != "Enabled":
            problems.append(f"{self.target.env}_LOCK_MODE is set but the bucket has no Object Lock")
        return {
            "bucket": self.bucket,
            "prefix": self.prefix,
            "endpoint": self.target.endpoint or "aws",
            "region": self.target.region or None,
            "versioning": versioning or "off",
            "object_lock": lock.get("ObjectLockEnabled") == "Enabled",
            "default_retention": (lock.get("Rule") or {}).get("DefaultRetention"),
            "lock_requested": {"mode": self.lock_mode, "days": self.lock_days}
            if self.lock_mode
            else None,
            "problems": problems,
            "ok": not problems,
        }

    def _head(self, key: str) -> dict[str, Any] | None:
        try:
            head: dict[str, Any] = self._client.head_object(Bucket=self.bucket, Key=key)
        except Exception as exc:
            if _code(exc) in _MISSING:
                return None
            raise _unavailable("head", exc) from exc
        return head

    # -- push --------------------------------------------------------------------------------
    def _extra(self, digest: str) -> dict[str, Any]:
        extra: dict[str, Any] = {"Metadata": {"sha256": digest}}
        if self.sse:
            extra["ServerSideEncryption"] = self.sse
            if self.sse == "aws:kms":
                extra["SSEKMSKeyId"] = self.target.kms_key_id
        if self.lock_mode:
            extra["ObjectLockMode"] = self.lock_mode
            extra["ObjectLockRetainUntilDate"] = dt.datetime.now(dt.UTC) + dt.timedelta(
                days=self.lock_days
            )
            extra["ChecksumAlgorithm"] = "SHA256"  # S3 requires a checksum on locked writes
        return extra

    def _confirm(self, key: str, digest: str, size: int, extra: dict[str, Any]) -> dict[str, Any]:
        head = self._head(key)
        if head is None:
            raise EngineError("offsite_incomplete", "The uploaded copy cannot be found.")
        if (
            int(head.get("ContentLength", -1)) != size
            or head.get("Metadata", {}).get("sha256") != digest
        ):
            raise EngineError("offsite_corrupt", "The off-site copy does not match the archive.")
        if self.sse and head.get("ServerSideEncryption") != self.sse:
            raise EngineError(
                "offsite_unencrypted", "The bucket did not confirm the requested encryption."
            )
        until = head.get("ObjectLockRetainUntilDate")
        if self.lock_mode:
            wanted = extra["ObjectLockRetainUntilDate"] - dt.timedelta(minutes=5)
            if head.get("ObjectLockMode") != self.lock_mode or not (
                isinstance(until, dt.datetime) and until >= wanted
            ):
                raise EngineError(
                    "offsite_unlocked", "The bucket did not confirm the requested Object Lock."
                )
        return {
            "version_id": head.get("VersionId"),
            "locked_until": until.isoformat() if isinstance(until, dt.datetime) else None,
            "lock_mode": head.get("ObjectLockMode"),
        }

    def _upload(self, path: Path, key: str) -> dict[str, Any]:
        from boto3.s3.transfer import TransferConfig  # noqa: PLC0415

        from axiom_api.backup import _sha256_size  # noqa: PLC0415

        if self._head(key) is not None:
            raise EngineError(
                "offsite_exists", f"{key} is already stored off-site; copies are never replaced."
            )
        digest, size = _sha256_size(path)
        extra = self._extra(digest)
        try:
            self._client.upload_file(
                str(path),
                self.bucket,
                key,
                ExtraArgs=extra,
                Config=TransferConfig(multipart_threshold=_PART, multipart_chunksize=_PART),
            )
        except Exception as exc:
            raise _unavailable("put", exc) from exc
        return {
            "key": key,
            "bytes": size,
            "sha256": digest,
            **self._confirm(key, digest, size, extra),
        }

    def push(self, archive: Path) -> dict[str, Any]:
        if not archive.is_file():
            raise EngineError("not_found", "No such archive.")
        if not ARCHIVE_NAME_RE.match(archive.name):
            raise EngineError(
                "offsite_name",
                "Only archives named axiom-backup-<UTC>.zip.enc are copied off-site.",
            )
        if not backup_crypto.is_encrypted(archive):
            raise EngineError("offsite_unencrypted", "Only encrypted backups are copied off-site.")
        check = self.check()
        if not check["ok"]:
            raise EngineError("offsite_unsafe", "; ".join(check["problems"]))
        sig = signature_path(archive)
        out = self._upload(archive, self.prefix + archive.name)
        out["signature"] = self._upload(sig, self.prefix + sig.name) if sig.is_file() else None
        return out

    # -- generic write-once objects (ADR-029) ------------------------------------------------
    def put_file(self, path: Path, name: str) -> dict[str, Any]:
        """Store ``path`` as ``<prefix><name>``: never replaces, lock and checksum read back."""
        return self._upload(path, self.prefix + name)

    def get_file(self, name: str, dest: Path) -> dict[str, Any]:
        """Download ``<prefix><name>`` to ``dest`` (not overwritten), checked against its sha256."""
        return self._download(self.prefix + name, dest)

    def list_keys(self, sub: str) -> list[str]:
        """Names (without the prefix) under ``<prefix><sub>``, sorted."""
        names: list[str] = []
        token: str | None = None
        while True:
            kwargs: dict[str, Any] = {"Bucket": self.bucket, "Prefix": self.prefix + sub}
            if token:
                kwargs["ContinuationToken"] = token
            try:
                page = self._client.list_objects_v2(**kwargs)
            except Exception as exc:
                raise _unavailable("list", exc) from exc
            names += [str(o["Key"])[len(self.prefix) :] for o in page.get("Contents", [])]
            if not page.get("IsTruncated"):
                break
            token = page.get("NextContinuationToken")
        return sorted(names)

    # -- list / pull -------------------------------------------------------------------------
    def list(self) -> list[dict[str, Any]]:
        found: dict[str, dict[str, Any]] = {}
        sigs: set[str] = set()
        token: str | None = None
        while True:
            kwargs: dict[str, Any] = {"Bucket": self.bucket, "Prefix": self.prefix}
            if token:
                kwargs["ContinuationToken"] = token
            try:
                page = self._client.list_objects_v2(**kwargs)
            except Exception as exc:
                raise _unavailable("list", exc) from exc
            for obj in page.get("Contents", []):
                name = str(obj["Key"])[len(self.prefix) :]
                if ARCHIVE_NAME_RE.match(name):
                    modified = obj.get("LastModified")
                    found[name] = {
                        "name": name,
                        "bytes": int(obj.get("Size", 0)),
                        "last_modified": modified.isoformat()
                        if isinstance(modified, dt.datetime)
                        else None,
                    }
                elif _SIG_NAME_RE.match(name):
                    sigs.add(name)
            if not page.get("IsTruncated"):
                break
            token = page.get("NextContinuationToken")
        for name, item in found.items():
            item["signature"] = name + ".sig.json" in sigs
        return sorted(found.values(), key=lambda i: str(i["name"]), reverse=True)

    def _download(self, key: str, dest: Path) -> dict[str, Any]:
        head = self._head(key)
        if head is None:
            raise EngineError("not_found", f"{key} is not stored off-site.")
        want = head.get("Metadata", {}).get("sha256")
        size = int(head.get("ContentLength", -1))

        def write(tmp: Path) -> None:
            try:
                obj = self._client.get_object(Bucket=self.bucket, Key=key)
                with tmp.open("xb") as fh:
                    for chunk in obj["Body"].iter_chunks(_CHUNK):
                        fh.write(chunk)
            except Exception as exc:
                raise _unavailable("get", exc) from exc

        from axiom_api.backup import _sha256_size  # noqa: PLC0415

        tmp = dest.with_name(f".{dest.name}.download")
        tmp.unlink(missing_ok=True)
        try:
            write(tmp)
            digest, got = _sha256_size(tmp)
            if digest != want or got != size:
                raise EngineError(
                    "offsite_corrupt", "The downloaded copy does not match its stored checksum."
                )
            publish(dest, tmp.replace)
        finally:
            tmp.unlink(missing_ok=True)
        return {"path": str(dest), "bytes": got, "sha256": digest}

    def pull(self, name: str, directory: Path) -> dict[str, Any]:
        if not ARCHIVE_NAME_RE.match(name):
            raise EngineError("offsite_name", "Give an archive name as listed by backup-list.")
        directory.mkdir(parents=True, exist_ok=True)
        out = self._download(self.prefix + name, directory / name)
        sig_key = self.prefix + name + ".sig.json"
        out["signature"] = (
            self._download(sig_key, directory / (name + ".sig.json"))
            if self._head(sig_key) is not None
            else None
        )
        return out
