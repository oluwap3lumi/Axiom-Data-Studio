"""S3-compatible object storage for artifact content (server mode, ``AXIOM_S3_BUCKET``).

Implements :class:`axiom_engine.storage.local.BlobRemote`. Keys are ``<prefix><locator>``,
where the locator is the content address ``blobs/sha256/<2 hex>/<62 hex>``, so a key never
contains user input. Each object carries its sha256 as user metadata *and* as an S3 SHA-256
checksum the server checks on upload; downloads are checked again by the store before use.

Encryption: the endpoint must be https unless it is on this computer (settings validation),
certificates are verified (optionally against ``AXIOM_S3_CA_FILE``), and with ``AXIOM_S3_SSE``
every upload requests server-side encryption and the response is checked to confirm it.

Errors never include credentials, keys or endpoint responses; callers get a stable code.
"""

from __future__ import annotations

import base64
import logging
from collections.abc import Iterator
from pathlib import Path
from typing import Any

from axiom_api.settings import Settings
from axiom_engine.errors import EngineError

log = logging.getLogger("axiom.objectstore")
_CHUNK = 1024 * 1024


def _unavailable(op: str, exc: Exception) -> EngineError:
    code = getattr(exc, "response", {}).get("Error", {}).get("Code", type(exc).__name__)
    log.warning("object store %s failed: %s", op, code)
    return EngineError(
        "object_store_unavailable",
        "The artifact object store could not be reached or refused the request.",
        {"operation": op, "reason": str(code)[:80]},
    )


class S3BlobRemote:
    def __init__(self, settings: Settings, client: Any = None) -> None:
        self.bucket = settings.s3_bucket
        self.prefix = settings.s3_prefix
        self.sse = settings.s3_sse
        self.kms_key_id = settings.s3_kms_key_id
        self._client = client if client is not None else self._make_client(settings)

    @staticmethod
    def _make_client(settings: Settings) -> Any:
        import boto3  # noqa: PLC0415 - server mode only
        from botocore.config import Config  # noqa: PLC0415

        config = Config(
            signature_version="s3v4",
            retries={"max_attempts": 5, "mode": "standard"},
            connect_timeout=10,
            read_timeout=60,
            # The API serves up to 40 requests at once (FastAPI's thread pool); botocore's
            # default of 10 pooled connections made busy hosts reopen connections (P8.5 load test).
            max_pool_connections=32,
            s3={"addressing_style": "path" if settings.s3_endpoint else "auto"},
        )
        return boto3.session.Session().client(
            "s3",
            endpoint_url=settings.s3_endpoint or None,
            region_name=settings.s3_region or "us-east-1",
            aws_access_key_id=settings.s3_access_key_id,
            aws_secret_access_key=settings.s3_secret_access_key,
            verify=settings.s3_ca_file or True,
            config=config,
        )

    def _key(self, locator: str) -> str:
        return self.prefix + locator

    def check(self) -> None:
        """Fail fast at start-up if the bucket is missing or the credentials are wrong."""
        try:
            self._client.head_bucket(Bucket=self.bucket)
        except Exception as exc:
            raise _unavailable("check", exc) from exc

    def has(self, locator: str, hex_digest: str, byte_size: int) -> bool:
        from botocore.exceptions import ClientError  # noqa: PLC0415

        try:
            head = self._client.head_object(Bucket=self.bucket, Key=self._key(locator))
        except ClientError as exc:
            if exc.response.get("Error", {}).get("Code") in ("404", "NoSuchKey", "NotFound"):
                return False
            raise _unavailable("head", exc) from exc
        except Exception as exc:
            raise _unavailable("head", exc) from exc
        stored = head.get("Metadata", {}).get("sha256")
        if int(head.get("ContentLength", -1)) != byte_size or stored != hex_digest:
            raise EngineError(
                "artifact_corrupt", "Stored object does not match its content address."
            )
        return True

    def put(self, locator: str, path: Path, hex_digest: str, byte_size: int) -> None:
        extra: dict[str, Any] = {}
        if self.sse:
            extra["ServerSideEncryption"] = self.sse
            if self.sse == "aws:kms":
                extra["SSEKMSKeyId"] = self.kms_key_id
        checksum = base64.b64encode(bytes.fromhex(hex_digest)).decode("ascii")
        try:
            with path.open("rb") as body:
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
        if self.sse and response.get("ServerSideEncryption") != self.sse:
            raise EngineError(
                "object_store_unencrypted",
                "The object store did not confirm server-side encryption for an upload.",
                {"requested": self.sse},
            )

    def fetch(self, locator: str, dest: Path) -> None:
        try:
            obj = self._client.get_object(Bucket=self.bucket, Key=self._key(locator))
            with dest.open("wb") as fh:
                for chunk in obj["Body"].iter_chunks(_CHUNK):
                    fh.write(chunk)
        except Exception as exc:
            code = getattr(exc, "response", {}).get("Error", {}).get("Code")
            if code in ("404", "NoSuchKey", "NotFound"):
                raise EngineError(
                    "artifact_missing", "Artifact content is missing from the object store."
                ) from exc
            raise _unavailable("get", exc) from exc

    def list_blobs(self) -> Iterator[tuple[str, int]]:
        start = self.prefix + "blobs/sha256/"
        try:
            pages = self._client.get_paginator("list_objects_v2").paginate(
                Bucket=self.bucket, Prefix=start
            )
            for page in pages:
                for item in page.get("Contents", []):
                    yield item["Key"][len(self.prefix) :], int(item["Size"])
        except Exception as exc:
            raise _unavailable("list", exc) from exc


def remote_for(settings: Settings) -> S3BlobRemote | None:
    return S3BlobRemote(settings) if settings.object_store else None
