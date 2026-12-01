"""Workspace maintenance: stale staging cleanup and orphaned-blob reporting.

* ``staging/`` holds per-operation scratch directories only (never committed artifacts), so
  directories older than the threshold are safe to delete.
* Orphaned blobs (content on disk with no metadata reference, e.g. after a crash between
  blob commit and the metadata transaction) are **reported, never deleted**: Build.md §4
  allows garbage collection only after reference checks and explicit owner approval.
"""

from __future__ import annotations

import shutil
import time
from dataclasses import dataclass

from sqlalchemy import select
from sqlalchemy.orm import Session

from axiom_api.persistence.models import Artifact
from axiom_engine.storage.local import LocalArtifactStore

STALE_STAGING_SECONDS = 24 * 3600


@dataclass(frozen=True)
class OrphanReport:
    orphan_count: int
    orphan_bytes: int
    sample_locators: list[str]


def cleanup_stale_staging(
    store: LocalArtifactStore, *, older_than_seconds: int = STALE_STAGING_SECONDS
) -> int:
    root = store.root / "staging"
    cutoff = time.time() - older_than_seconds
    removed = 0
    for entry in root.iterdir():
        if entry.is_dir() and not entry.is_symlink() and entry.stat().st_mtime < cutoff:
            shutil.rmtree(entry, ignore_errors=True)
            removed += 1
    return removed


def find_orphan_blobs(session: Session, store: LocalArtifactStore) -> OrphanReport:
    referenced = set(session.scalars(select(Artifact.locator)).all())
    blobs_root = store.root / "blobs" / "sha256"
    count = size = 0
    sample: list[str] = []
    for path in blobs_root.glob("*/*"):
        if not path.is_file():
            continue
        locator = path.relative_to(store.root).as_posix()
        if locator not in referenced:
            count += 1
            size += path.stat().st_size
            if len(sample) < 20:
                sample.append(locator)
    return OrphanReport(orphan_count=count, orphan_bytes=size, sample_locators=sample)
