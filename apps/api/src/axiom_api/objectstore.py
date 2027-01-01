"""S3-compatible object storage for artifact content (server mode, ``AXIOM_S3_BUCKET``).

Implements :class:`axiom_engine.storage.local.BlobRemote`. Keys are ``<prefix><locator>``,
where the locator is the content address ``blobs/sha256/<2 hex>/<62 hex>``, so a key never
contains user input. Each object carries its sha256 as user metadata *and* as an S3 SHA-256
checksum the server checks on upload; downloads are checked again by the store before use.

ADR-024:

* **Transport:** https with certificate verification (optionally ``AXIOM_S3_CA_FILE``); http
  only to this computer with AXIOM_S3_ALLOW_LOOPBACK_HTTP=1 (settings validation).
* **At rest:** with ``AXIOM_S3_SSE`` every upload requests SSE-S3 or SSE-KMS and the response
  must confirm it (and the KMS key, when configured as an ARN). An existing object that is not
  encrypted that way is uploaded again instead of being reused.
* **Bucket checks** at start-up (``verify_bucket``): anonymous requests must be refused; no
  public ACL grants, public policy or (strict) unblocked public access; versioning when
  required. Providers differ: what one cannot report is "unverified", never assumed safe.
* **No presigned URLs.** Objects are only ever read and written by Axiom's own processes;
  browsers download through the API, which checks project membership on every request.
* **Logs and errors** carry an operation and the provider's error code only, never keys,
  credentials, URLs or response bodies. The SDK's own loggers are held at WARNING.
* **Deletion** is only for unreferenced objects older than the grace period
  (``services/storage_gc.py``); reused content older than half of it is uploaded again, so
  its timestamp always shows it is live.
"""

from __future__ import annotations

import base64
import datetime as dt
import logging
from collections.abc import Iterator
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

from axiom_api.settings import LOOPBACK_HOSTS, Settings
from axiom_api.telemetry import OBJECT_STORE_ERRORS, InstrumentedClient
from axiom_engine.errors import EngineError

log = logging.getLogger("axiom.objectstore")
_CHUNK = 1024 * 1024
# S3's limit for one PUT. Axiom uploads in one request so that an object appears whole or not
# at all (no multipart leftovers); larger content is refused before anything is sent.
MAX_PUT_BYTES = 5 * 1024**3
_MISSING = ("404", "NoSuchKey", "NotFound")
_DENIED = ("AccessDenied", "403", "AllAccessDisabled", "Forbidden")
_PUBLIC_GROUPS = (
    "http://acs.amazonaws.com/groups/global/AllUsers",
    "http://acs.amazonaws.com/groups/global/AuthenticatedUsers",
)
# Loggers that, at DEBUG, print request URLs, headers and signatures.
SDK_LOGGERS = ("botocore", "boto3", "s3transfer", "urllib3")


def _code(exc: Exception) -> str:
    return str(getattr(exc, "response", {}).get("Error", {}).get("Code", type(exc).__name__))


def _unavailable(op: str, exc: Exception) -> EngineError:
    code = _code(exc)
    OBJECT_STORE_ERRORS.inc(operation=op)
    log.warning("object store %s failed: %s", op, code[:80])
    return EngineError(
        "object_store_unavailable",
        "The artifact object store could not be reached or refused the request.",
        {"operation": op, "reason": code[:80]},
    )


def quiet_sdk_loggers() -> None:
    """Keep the AWS SDK's request logging (URLs, headers, signatures) out of every log."""
    for name in SDK_LOGGERS:
        logger = logging.getLogger(name)
        if logger.level < logging.WARNING:  # NOTSET too: a DEBUG root would reach it later
            logger.setLevel(logging.WARNING)


def _judge_policy(text: str) -> BucketCheck:
    """A policy without a status API: an unconditional Allow to everyone is public; anything
    else is for a person to read (conditions can make a policy public or not)."""
    import json  # noqa: PLC0415

    try:
        statements = json.loads(text).get("Statement", [])
    except (ValueError, AttributeError):
        return BucketCheck("policy", "unverified", "the bucket policy could not be read")
    if isinstance(statements, dict):
        statements = [statements]
    for st in statements:
        principal = st.get("Principal") if isinstance(st, dict) else None
        everyone = principal == "*" or (
            isinstance(principal, dict) and "*" in str(principal.get("AWS", ""))
        )
        if st.get("Effect") == "Allow" and everyone and not st.get("Condition"):
            return BucketCheck("policy", "unsafe", "the bucket policy allows everyone")
    return BucketCheck("policy", "unverified", "a bucket policy exists; review who it allows")


@dataclass(frozen=True)
class BucketCheck:
    name: str
    status: str  # ok | unsafe | unverified | info
    detail: str


@dataclass(frozen=True)
class StoredObject:
    locator: str
    byte_size: int
    last_modified: dt.datetime
    version_id: str | None = None  # versioned buckets only


class S3BlobRemote:
    def __init__(self, settings: Settings, client: Any = None, anonymous: Any = None) -> None:
        self.settings = settings
        self.bucket = settings.s3_bucket
        self.prefix = settings.s3_prefix
        self.sse = "" if settings.s3_sse == "none" else settings.s3_sse
        self.kms_key_id = settings.s3_kms_key_id
        # Content older than this is uploaded again when reused (see storage_gc).
        self.refresh_after = dt.timedelta(days=settings.s3_orphan_grace_days / 2)
        # ADR-027: every call is timed and counted (operation and outcome only).
        self._client = InstrumentedClient(
            client if client is not None else self._make_client(settings)
        )
        self._anonymous = anonymous

    @staticmethod
    def _make_client(settings: Settings, *, unsigned: bool = False) -> Any:
        import boto3  # noqa: PLC0415 - server mode only
        from botocore import UNSIGNED  # noqa: PLC0415
        from botocore.config import Config  # noqa: PLC0415

        quiet_sdk_loggers()
        config = Config(
            signature_version=UNSIGNED if unsigned else "s3v4",
            retries={"max_attempts": 5, "mode": "standard"},
            connect_timeout=10,
            read_timeout=60,
            # The API serves up to 40 requests at once (FastAPI's thread pool); botocore's
            # default of 10 pooled connections made busy hosts reopen connections (P8.5 load test).
            max_pool_connections=32,
            s3={"addressing_style": "path" if settings.s3_endpoint else "auto"},
            # Only send and require checksums where the operation needs them (some providers
            # reject the newer default trailing checksums); uploads always carry SHA-256.
            request_checksum_calculation="when_required",
            response_checksum_validation="when_required",
        )
        credentials: dict[str, Any] = {}
        if not unsigned:
            credentials = {
                "aws_access_key_id": settings.s3_access_key_id,
                "aws_secret_access_key": settings.s3_secret_access_key,
            }
        return boto3.session.Session().client(
            "s3",
            endpoint_url=settings.s3_endpoint or None,
            region_name=settings.s3_region or "us-east-1",
            verify=settings.s3_ca_file or True,
            config=config,
            **credentials,
        )

    def _key(self, locator: str) -> str:
        return self.prefix + locator

    def check(self) -> None:
        """Readiness: the bucket answers and the credentials work (cheap; every probe)."""
        try:
            self._client.head_bucket(Bucket=self.bucket)
        except Exception as exc:
            raise _unavailable("check", exc) from exc

    # -- bucket posture ----------------------------------------------------------------
    def inspect_bucket(self) -> list[BucketCheck]:
        """What the provider shows about the bucket's exposure, encryption and versioning.

        Read-only requests only. Anything the provider does not implement, or the
        credentials may not read, is ``unverified``: never taken as safe."""
        checks = [self._transport(), *self._anonymous_checks(), self._acl(), self._policy()]
        checks += [self._public_access_block(), self._ownership(), self._versioning()]
        checks += [self._default_encryption(), self._object_lock()]
        return checks

    def verify_bucket(self) -> list[BucketCheck]:
        """Start-up: refuse an unsafe bucket (and, with ``strict``, an unverified one)."""
        self.check()
        checks = self.inspect_bucket()
        unsafe = [c for c in checks if c.status == "unsafe"]
        unverified = [c for c in checks if c.status == "unverified"]
        if unsafe or (self.settings.s3_checks == "strict" and unverified):
            failed = unsafe + (unverified if self.settings.s3_checks == "strict" else [])
            raise EngineError(
                "object_store_unsafe",
                "The artifact bucket failed its security checks: "
                + "; ".join(f"{c.name}: {c.detail}" for c in failed),
                {"checks": [asdict(c) for c in failed]},
            )
        for c in unverified:
            log.warning("object store check unverified: %s (%s)", c.name, c.detail)
        return checks

    def _call(self, name: str, fn: Any) -> tuple[Any, str | None]:
        try:
            return fn(), None
        except Exception as exc:  # noqa: BLE001 - classified by the caller
            return None, _code(exc)

    def _transport(self) -> BucketCheck:
        endpoint = self.settings.s3_endpoint
        if not endpoint or endpoint.startswith("https://"):
            return BucketCheck("transport", "ok", "https with certificate verification")
        from urllib.parse import urlsplit  # noqa: PLC0415

        host = urlsplit(endpoint).hostname
        if host in LOOPBACK_HOSTS:
            status = "unverified" if self.settings.server_mode else "info"
            return BucketCheck("transport", status, "plain http to this computer (tests only)")
        return BucketCheck("transport", "unsafe", "plain http")

    def _anonymous_client(self) -> Any:
        if self._anonymous is None:
            self._anonymous = self._make_client(self.settings, unsigned=True)
        return self._anonymous

    def _anonymous_checks(self) -> list[BucketCheck]:
        anon = self._anonymous_client()
        out: list[BucketCheck] = []
        listed, code = self._call(
            "anonymous list",
            lambda: anon.list_objects_v2(Bucket=self.bucket, Prefix=self.prefix, MaxKeys=1),
        )
        if listed is not None:
            out.append(BucketCheck("anonymous_list", "unsafe", "anyone can list objects"))
        elif code in _DENIED:
            out.append(BucketCheck("anonymous_list", "ok", "refused without credentials"))
        else:
            out.append(BucketCheck("anonymous_list", "unverified", f"provider answered {code}"))
        sample, _ = self._call(
            "list",
            lambda: self._client.list_objects_v2(Bucket=self.bucket, Prefix=self.prefix, MaxKeys=1),
        )
        contents = (sample or {}).get("Contents") or []
        if not contents:
            out.append(BucketCheck("anonymous_read", "info", "no object to try yet"))
            return out
        key = contents[0]["Key"]
        got, code = self._call(
            "anonymous get", lambda: anon.head_object(Bucket=self.bucket, Key=key)
        )
        if got is not None:
            out.append(BucketCheck("anonymous_read", "unsafe", "anyone can read objects"))
        elif code in _DENIED:
            out.append(BucketCheck("anonymous_read", "ok", "refused without credentials"))
        else:
            out.append(BucketCheck("anonymous_read", "unverified", f"provider answered {code}"))
        return out

    def _acl(self) -> BucketCheck:
        acl, code = self._call("acl", lambda: self._client.get_bucket_acl(Bucket=self.bucket))
        if acl is None:
            return BucketCheck("acl", "unverified", f"cannot read the bucket ACL ({code})")
        public = [
            g.get("Permission", "")
            for g in acl.get("Grants", [])
            if g.get("Grantee", {}).get("URI") in _PUBLIC_GROUPS
        ]
        if public:
            return BucketCheck("acl", "unsafe", f"public ACL grants: {', '.join(public)}")
        return BucketCheck("acl", "ok", "no public grants")

    def _policy(self) -> BucketCheck:
        status, code = self._call(
            "policy status", lambda: self._client.get_bucket_policy_status(Bucket=self.bucket)
        )
        if status is not None:
            if status.get("PolicyStatus", {}).get("IsPublic"):
                return BucketCheck("policy", "unsafe", "the bucket policy makes it public")
            return BucketCheck("policy", "ok", "the bucket policy is not public")
        # No policy-status API (most S3-compatible providers): read the policy itself.
        policy, code = self._call(
            "policy", lambda: self._client.get_bucket_policy(Bucket=self.bucket)
        )
        if policy is None:
            if code == "NoSuchBucketPolicy":
                return BucketCheck("policy", "ok", "no bucket policy")
            return BucketCheck("policy", "unverified", f"cannot read the policy ({code})")
        return _judge_policy(str(policy.get("Policy", "")))

    def _public_access_block(self) -> BucketCheck:
        block, code = self._call(
            "public access block", lambda: self._client.get_public_access_block(Bucket=self.bucket)
        )
        if block is None:
            return BucketCheck(
                "public_access_block", "unverified", f"no bucket-level block found ({code})"
            )
        cfg = block.get("PublicAccessBlockConfiguration", {})
        names = (
            "BlockPublicAcls",
            "IgnorePublicAcls",
            "BlockPublicPolicy",
            "RestrictPublicBuckets",
        )
        off = [n for n in names if not cfg.get(n)]
        if off:
            return BucketCheck("public_access_block", "unverified", f"not set: {', '.join(off)}")
        return BucketCheck("public_access_block", "ok", "all four settings on")

    def _ownership(self) -> BucketCheck:
        own, code = self._call(
            "ownership", lambda: self._client.get_bucket_ownership_controls(Bucket=self.bucket)
        )
        if own is None:
            return BucketCheck("acls_disabled", "unverified", f"cannot read ownership ({code})")
        rules = own.get("OwnershipControls", {}).get("Rules", [])
        if any(r.get("ObjectOwnership") == "BucketOwnerEnforced" for r in rules):
            return BucketCheck("acls_disabled", "ok", "BucketOwnerEnforced: ACLs have no effect")
        return BucketCheck("acls_disabled", "unverified", "object ACLs are still honoured")

    def _versioning(self) -> BucketCheck:
        ver, code = self._call(
            "versioning", lambda: self._client.get_bucket_versioning(Bucket=self.bucket)
        )
        required = self.settings.s3_versioning == "required"
        if ver is None:
            status = "unsafe" if required else "unverified"
            return BucketCheck("versioning", status, f"cannot read versioning ({code})")
        state = ver.get("Status") or "never enabled"
        if state == "Enabled":
            return BucketCheck("versioning", "ok", "enabled")
        if required:
            return BucketCheck("versioning", "unsafe", f"required but {state}")
        return BucketCheck("versioning", "info", state)

    def _default_encryption(self) -> BucketCheck:
        enc, code = self._call(
            "encryption", lambda: self._client.get_bucket_encryption(Bucket=self.bucket)
        )
        rules = (enc or {}).get("ServerSideEncryptionConfiguration", {}).get("Rules", [])
        algorithms = [
            r.get("ApplyServerSideEncryptionByDefault", {}).get("SSEAlgorithm", "") for r in rules
        ]
        if self.sse:
            detail = f"every upload requests {self.sse} and must be confirmed"
            if algorithms:
                detail += f"; bucket default {', '.join(algorithms)}"
            return BucketCheck("encryption", "ok", detail)
        if algorithms:
            return BucketCheck("encryption", "ok", f"bucket default {', '.join(algorithms)}")
        return BucketCheck(
            "encryption", "unverified", f"AXIOM_S3_SSE=none and no bucket default found ({code})"
        )

    def _object_lock(self) -> BucketCheck:
        lock, code = self._call(
            "object lock", lambda: self._client.get_object_lock_configuration(Bucket=self.bucket)
        )
        if lock is None:
            return BucketCheck("object_lock", "info", f"not configured ({code})")
        cfg = lock.get("ObjectLockConfiguration", {})
        rule = cfg.get("Rule", {}).get("DefaultRetention", {})
        detail = cfg.get("ObjectLockEnabled", "Disabled")
        if rule:
            detail += f", default {rule.get('Mode')} {rule.get('Days') or rule.get('Years')}"
        return BucketCheck("object_lock", "info", detail)

    # -- objects -----------------------------------------------------------------------
    def _encrypted_as_configured(self, head: dict[str, Any]) -> bool:
        if not self.sse:
            return True
        if head.get("ServerSideEncryption") != self.sse:
            return False
        if self.sse != "aws:kms" or not self.kms_key_id.startswith("arn:"):
            return True  # an alias or bare id cannot be compared with the ARN S3 returns
        return head.get("SSEKMSKeyId") == self.kms_key_id

    def has(self, locator: str, hex_digest: str, byte_size: int) -> bool:
        """True if stored with this content, encrypted as configured and recent enough to be
        reused; raises if stored with different content."""
        try:
            head = self._client.head_object(Bucket=self.bucket, Key=self._key(locator))
        except Exception as exc:
            if _code(exc) in _MISSING:
                return False
            raise _unavailable("head", exc) from exc
        stored = head.get("Metadata", {}).get("sha256")
        if int(head.get("ContentLength", -1)) != byte_size or stored != hex_digest:
            raise EngineError(
                "artifact_corrupt", "Stored object does not match its content address."
            )
        if not self._encrypted_as_configured(head):
            log.info("object store: re-encrypting reused content")
            return False  # uploaded again, now encrypted as configured
        modified = head.get("LastModified")
        if isinstance(modified, dt.datetime):
            age = dt.datetime.now(dt.UTC) - modified
            if age > self.refresh_after:
                return False  # uploaded again: a fresh timestamp keeps it out of deletion
        return True

    def describe(self, locator: str) -> tuple[str | None, int] | None:
        """ADR-028 recovery checks: the stored sha256 metadata and size, or None if absent."""
        try:
            head = self._client.head_object(Bucket=self.bucket, Key=self._key(locator))
        except Exception as exc:
            if _code(exc) in _MISSING:
                return None
            raise _unavailable("head", exc) from exc
        return head.get("Metadata", {}).get("sha256"), int(head.get("ContentLength", -1))

    def put(self, locator: str, path: Path, hex_digest: str, byte_size: int) -> None:
        if byte_size > MAX_PUT_BYTES:
            raise EngineError(
                "object_too_large",
                "This content is larger than 5 GiB, the most the object store takes in one upload.",
                {"byte_size": byte_size, "limit": MAX_PUT_BYTES},
            )
        extra: dict[str, Any] = {}
        if self.sse:
            extra["ServerSideEncryption"] = self.sse
            if self.sse == "aws:kms":
                extra["SSEKMSKeyId"] = self.kms_key_id
        checksum = base64.b64encode(bytes.fromhex(hex_digest)).decode("ascii")
        try:
            with path.open("rb") as body:
                # One PUT: the object appears whole or not at all (no multipart leftovers);
                # never an ACL, so objects stay private to the bucket owner.
                response = self._client.put_object(
                    Bucket=self.bucket,
                    Key=self._key(locator),
                    Body=body,
                    ContentLength=byte_size,
                    ContentType="application/octet-stream",
                    Metadata={"sha256": hex_digest},
                    ChecksumSHA256=checksum,
                    **extra,
                )
        except Exception as exc:
            raise _unavailable("put", exc) from exc
        if not self._encrypted_as_configured(response):
            OBJECT_STORE_ERRORS.inc(operation="put")
            raise EngineError(
                "object_store_unencrypted",
                "The object store did not confirm the requested server-side encryption.",
                {"requested": self.sse},
            )

    def fetch(self, locator: str, dest: Path) -> None:
        try:
            obj = self._client.get_object(Bucket=self.bucket, Key=self._key(locator))
            with dest.open("wb") as fh:
                for chunk in obj["Body"].iter_chunks(_CHUNK):
                    fh.write(chunk)
        except Exception as exc:
            if _code(exc) in _MISSING:
                raise EngineError(
                    "artifact_missing", "Artifact content is missing from the object store."
                ) from exc
            raise _unavailable("get", exc) from exc

    def objects(self) -> Iterator[StoredObject]:
        """Every stored blob with its size and last-modified time."""
        start = self.prefix + "blobs/sha256/"
        try:
            pages = self._client.get_paginator("list_objects_v2").paginate(
                Bucket=self.bucket, Prefix=start
            )
            for page in pages:
                for item in page.get("Contents", []):
                    yield StoredObject(
                        item["Key"][len(self.prefix) :], int(item["Size"]), item["LastModified"]
                    )
        except Exception as exc:
            raise _unavailable("list", exc) from exc

    def list_blobs(self) -> Iterator[tuple[str, int]]:
        for obj in self.objects():
            yield obj.locator, obj.byte_size

    def versioning_enabled(self) -> bool:
        """False also when the provider cannot say (treated as unversioned: no undo)."""
        ver, _ = self._call(
            "versioning", lambda: self._client.get_bucket_versioning(Bucket=self.bucket)
        )
        return bool(ver) and ver.get("Status") == "Enabled"

    def can_reach(self, bucket: str) -> str:
        """``denied`` if these credentials are refused by another bucket (as they should be),
        ``allowed`` if they may list it, else the provider's answer."""
        listed, code = self._call(
            "other bucket", lambda: self._client.list_objects_v2(Bucket=bucket, MaxKeys=1)
        )
        if listed is not None:
            return "allowed"
        return "denied" if code in _DENIED else f"unverified ({code})"

    def stat(self, locator: str) -> StoredObject | None:
        """The current version's size, time and version id; None if the object is gone."""
        try:
            head = self._client.head_object(Bucket=self.bucket, Key=self._key(locator))
        except Exception as exc:
            if _code(exc) in _MISSING:
                return None
            raise _unavailable("head", exc) from exc
        modified = head.get("LastModified")
        if not isinstance(modified, dt.datetime):
            raise EngineError(
                "object_store_unavailable",
                "The object store did not report when the object was written.",
                {"operation": "head", "reason": "no LastModified"},
            )
        version = head.get("VersionId")
        version = None if version in (None, "null") else str(version)
        return StoredObject(locator, int(head.get("ContentLength", 0)), modified, version)

    def other_versions(self, locator: str, version_id: str) -> list[str]:
        """Ids of object versions (not delete markers) of this key other than ``version_id``
        that are at least as new as it: content uploaded while it was being deleted."""
        key = self._key(locator)
        try:
            listed = self._client.list_object_versions(Bucket=self.bucket, Prefix=key)
        except Exception as exc:
            raise _unavailable("list versions", exc) from exc
        versions = [v for v in listed.get("Versions", []) if v.get("Key") == key]
        mine = next((v for v in versions if v.get("VersionId") == version_id), None)
        if mine is None:
            return []
        return [
            str(v["VersionId"])
            for v in versions
            if v.get("VersionId") != version_id and v["LastModified"] >= mine["LastModified"]
        ]

    def delete(self, locator: str) -> str | None:
        """Delete the current version; returns the delete marker's version id (versioned
        buckets: the delete can be undone), else None."""
        try:
            response = self._client.delete_object(Bucket=self.bucket, Key=self._key(locator))
        except Exception as exc:
            raise _unavailable("delete", exc) from exc
        if response.get("DeleteMarker") and response.get("VersionId"):
            return str(response["VersionId"])
        return None

    def undelete(self, locator: str, marker_version: str) -> None:
        """Remove a delete marker, which makes the previous version current again."""
        try:
            self._client.delete_object(
                Bucket=self.bucket, Key=self._key(locator), VersionId=marker_version
            )
        except Exception as exc:
            raise _unavailable("undelete", exc) from exc


def remote_for(settings: Settings) -> S3BlobRemote | None:
    return S3BlobRemote(settings) if settings.object_store else None
