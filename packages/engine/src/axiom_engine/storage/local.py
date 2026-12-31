"""Local content-addressed artifact store.

Layout under the workspace root (``AXIOM_HOME``)::

    blobs/sha256/<2 hex>/<62 hex>   immutable content-addressed files (read-only)
    staging/<uuid>/                 per-operation scratch space (same volume => atomic rename)

Only generated identifiers ever become path components; user-supplied file names are never
used as paths. Locators stored in metadata are *relative* and validated on resolution.

With a ``remote`` (server mode: S3-compatible object storage) the remote is the durable copy
and ``blobs/`` is a cache: ``commit_file`` returns only after the upload is confirmed, and
``resolve`` downloads a missing blob into staging, checks it against the sha256 in its name and
only then moves it into the cache. Engine code keeps working with local, verified paths.
"""

from __future__ import annotations

import contextlib
import hashlib
import os
import re
import shutil
import stat
import uuid
from collections.abc import Iterable, Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

from axiom_engine.errors import EngineError

_LOCATOR_RE = re.compile(r"^blobs/sha256/([0-9a-f]{2})/([0-9a-f]{62})$")
_CHUNK = 1024 * 1024


def force_rmtree(path: Path) -> bool:
    """Remove a scratch tree even if a job removed its own permissions (ADR-026).

    Never follows symbolic links (``shutil.rmtree`` removes links, not their targets).
    Directories a job made unreadable or unwritable get owner permissions back and the
    removal is retried. Returns whether the tree is gone."""

    def retry(func: object, failed: str, _exc: object) -> None:
        for target in (os.path.dirname(failed), failed):
            try:
                st = os.lstat(target)
            except OSError:
                continue
            if stat.S_ISDIR(st.st_mode):
                with contextlib.suppress(OSError):
                    os.chmod(target, stat.S_IRWXU)
        with contextlib.suppress(OSError):
            if os.path.isdir(failed) and not os.path.islink(failed):
                shutil.rmtree(failed, ignore_errors=True)
            else:
                os.unlink(failed)

    for _ in range(3):
        if not os.path.lexists(path):
            return True
        shutil.rmtree(path, onerror=retry)
    return not os.path.lexists(path)


@dataclass(frozen=True)
class StoredBlob:
    digest: str  # "sha256:<hex>"
    locator: str  # relative, portable
    byte_size: int


def sha256_file(path: Path) -> tuple[str, int]:
    h = hashlib.sha256()
    size = 0
    with path.open("rb") as fh:
        while chunk := fh.read(_CHUNK):
            h.update(chunk)
            size += len(chunk)
    return h.hexdigest(), size


class BlobRemote(Protocol):
    """Durable blob storage behind the local cache (implemented for S3 in axiom_api)."""

    def has(self, locator: str, hex_digest: str, byte_size: int) -> bool:
        """True if stored with this content; raises if stored with different content."""

    def put(self, locator: str, path: Path, hex_digest: str, byte_size: int) -> None: ...

    def fetch(self, locator: str, dest: Path) -> None: ...

    def list_blobs(self) -> Iterator[tuple[str, int]]:
        """Every stored (locator, byte size)."""


class LocalArtifactStore:
    def __init__(
        self, root: Path, remote: BlobRemote | None = None, *, staging_root: Path | None = None
    ) -> None:
        """``staging_root``: where scratch directories are made (default ``root/staging``);
        a job process gets its own job directory here, so it never needs the shared one."""
        self.root = root.resolve()
        self.remote = remote
        self.staging_root = (staging_root or self.root / "staging").resolve()
        (self.root / "blobs" / "sha256").mkdir(parents=True, exist_ok=True)
        self.staging_root.mkdir(parents=True, exist_ok=True)

    # -- staging -----------------------------------------------------------------------
    def new_staging_dir(self) -> Path:
        path = self.staging_root / uuid.uuid4().hex
        path.mkdir(parents=True, exist_ok=False)
        return path

    def remove_staging_dir(self, path: Path) -> None:
        resolved = path.resolve()
        staging_root = self.staging_root
        if resolved.parent != staging_root:
            raise EngineError("unsafe_path", "Refusing to remove a path outside staging.")
        force_rmtree(resolved)

    def write_stream_to_staging(
        self, chunks: Iterable[bytes], max_bytes: int, staging_dir: Path
    ) -> tuple[Path, str, int]:
        """Write a byte stream to staging, enforcing ``max_bytes`` while streaming."""
        target = staging_dir / "upload.bin"
        h = hashlib.sha256()
        size = 0
        with target.open("wb") as fh:
            for chunk in chunks:
                size += len(chunk)
                if size > max_bytes:
                    fh.close()
                    target.unlink(missing_ok=True)
                    raise EngineError(
                        "upload_too_large",
                        f"The file exceeds the configured limit of {max_bytes} bytes.",
                        {"max_bytes": max_bytes},
                    )
                h.update(chunk)
                fh.write(chunk)
        return target, h.hexdigest(), size

    # -- blobs -------------------------------------------------------------------------
    def commit_file(self, src: Path) -> StoredBlob:
        """Move a staged file into the blob store atomically. Idempotent per content."""
        hex_digest, size = sha256_file(src)
        locator = f"blobs/sha256/{hex_digest[:2]}/{hex_digest[2:]}"
        if self.remote is not None and not self.remote.has(locator, hex_digest, size):
            self.remote.put(locator, src, hex_digest, size)
        self._place(src, locator, hex_digest, size)
        return StoredBlob(digest=f"sha256:{hex_digest}", locator=locator, byte_size=size)

    def _place(self, src: Path, locator: str, hex_digest: str, size: int) -> None:
        """Move a verified file into ``blobs/`` (or drop it if an identical copy exists)."""
        dest = self.root / locator
        dest.parent.mkdir(parents=True, exist_ok=True)
        if not dest.exists():
            try:
                os.replace(src, dest)
            except PermissionError:
                # Windows: another process placed the (read-only) blob first.
                if not dest.exists():
                    raise
            else:
                dest.chmod(stat.S_IREAD | stat.S_IRGRP | stat.S_IROTH)
                return
        existing_hex, existing_size = sha256_file(dest)
        if existing_hex != hex_digest or existing_size != size:
            raise EngineError("artifact_corrupt", "Existing blob failed checksum validation.")
        src.unlink(missing_ok=True)

    def resolve(self, locator: str) -> Path:
        """Resolve a stored relative locator to a path, rejecting anything unexpected."""
        if not _LOCATOR_RE.match(locator):
            raise EngineError("invalid_locator", "Artifact locator is not valid.")
        path = self.root / locator
        if path.is_symlink():
            raise EngineError("unsafe_path", "Artifact path is a symbolic link.")
        resolved = path.resolve()
        if not resolved.is_relative_to(self.root):
            raise EngineError("unsafe_path", "Artifact path escapes the workspace.")
        if not resolved.is_file():
            if self.remote is None:
                raise EngineError("artifact_missing", "Artifact content is missing from the store.")
            self._download(locator)
        return resolved

    def _download(self, locator: str) -> None:
        m = _LOCATOR_RE.match(locator)
        if m is None or self.remote is None:
            raise EngineError("invalid_locator", "Artifact locator is not valid.")
        expected = m.group(1) + m.group(2)
        staging = self.new_staging_dir()
        try:
            target = staging / "download.bin"
            self.remote.fetch(locator, target)
            hex_digest, size = sha256_file(target)
            if hex_digest != expected:
                raise EngineError(
                    "artifact_corrupt", "Downloaded artifact content failed checksum validation."
                )
            self._place(target, locator, hex_digest, size)
        finally:
            self.remove_staging_dir(staging)

    def verify(self, locator: str, digest: str) -> bool:
        hex_digest, _ = sha256_file(self.resolve(locator))
        return f"sha256:{hex_digest}" == digest
