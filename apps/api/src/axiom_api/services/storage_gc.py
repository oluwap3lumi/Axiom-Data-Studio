"""Deleting unreferenced object-store content (ADR-024): ``axiom-admin storage-delete-orphans``.

Build.md §4 allows garbage collection only after reference checks and explicit owner
approval, so nothing here runs on its own: the command is a dry run unless ``--confirm`` is
given, and every confirmed run is written to the audit log.

An object is deleted only if, *immediately before* its deletion:

* no artifact references it (checked again for each object, not once for the whole list);
* it is older than the grace period (``AXIOM_S3_ORPHAN_GRACE_DAYS``, default 30). Content
  that is still being imported is uploaded before its metadata is written, so it is young
  and unreferenced for a moment; and a reused object older than half the grace period is
  uploaded again rather than reused (``S3BlobRemote.has``), so live content never looks old.

After each deletion the reference is checked again. In a **versioned** bucket the delete only
adds a delete marker, which is removed again (restoring the object) if the content became
referenced or was uploaded again meanwhile; the deleted version stays recoverable until the
bucket's lifecycle rule expires noncurrent versions. In an **unversioned** bucket a deletion
cannot be undone: an object that became referenced in that moment is reported as
``lost`` (re-import the dataset). Use versioning.

Only the object store's copy is deleted; workspace caches (``blobs/``) are left alone.
"""

from __future__ import annotations

import datetime as dt
from dataclasses import dataclass, field

from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from axiom_api.objectstore import S3BlobRemote, StoredObject
from axiom_api.persistence.db import session_scope
from axiom_api.persistence.models import Artifact
from axiom_engine.errors import EngineError


@dataclass
class GcReport:
    older_than_days: int
    confirmed: bool
    versioned: bool
    candidates: int = 0
    candidate_bytes: int = 0
    deleted: int = 0
    deleted_bytes: int = 0
    skipped: int = 0  # referenced, uploaded again or gone by the time it was its turn
    restored: int = 0  # deleted, then undone: referenced or uploaded again meanwhile
    failed: int = 0
    failure_reasons: dict[str, int] = field(default_factory=dict)
    lost: list[str] = field(default_factory=list)
    sample: list[str] = field(default_factory=list)


def _all_referenced(factory: sessionmaker[Session]) -> set[str]:
    with session_scope(factory, write=False) as s:
        return set(s.scalars(select(Artifact.locator)).all())


def _referenced(factory: sessionmaker[Session], locator: str) -> bool:
    with session_scope(factory, write=False) as s:
        found = s.scalars(select(Artifact.id).where(Artifact.locator == locator).limit(1))
        return found.first() is not None


def delete_orphans(
    factory: sessionmaker[Session],
    remote: S3BlobRemote,
    *,
    older_than_days: int,
    confirm: bool,
    now: dt.datetime | None = None,
) -> GcReport:
    grace = remote.settings.s3_orphan_grace_days
    if older_than_days < grace:
        raise EngineError(
            "invalid_request",
            f"--older-than-days must be at least AXIOM_S3_ORPHAN_GRACE_DAYS ({grace}).",
        )
    now = now or dt.datetime.now(dt.UTC)
    cutoff = now - dt.timedelta(days=older_than_days)
    referenced = _all_referenced(factory)
    candidates = [
        o for o in remote.objects() if o.locator not in referenced and o.last_modified < cutoff
    ]
    report = GcReport(older_than_days, confirm, remote.versioning_enabled())
    report.candidates = len(candidates)
    report.candidate_bytes = sum(o.byte_size for o in candidates)
    report.sample = [o.locator for o in candidates[:20]]
    if not confirm:
        return report
    for candidate in candidates:
        try:
            _delete_one(factory, remote, candidate, cutoff, report)
        except EngineError as exc:
            report.failed += 1
            reason = str(exc.details.get("reason", exc.code)) if exc.details else exc.code
            report.failure_reasons[reason] = report.failure_reasons.get(reason, 0) + 1
    return report


def _delete_one(
    factory: sessionmaker[Session],
    remote: S3BlobRemote,
    candidate: StoredObject,
    cutoff: dt.datetime,
    report: GcReport,
) -> None:
    locator = candidate.locator
    if _referenced(factory, locator):
        report.skipped += 1
        return
    current = remote.stat(locator)
    if current is None or current.last_modified >= cutoff:
        report.skipped += 1  # gone, or uploaded again since it was listed
        return
    marker = remote.delete(locator)
    revived = _referenced(factory, locator)
    if marker is not None:
        if not revived and current.version_id is not None:
            revived = bool(remote.other_versions(locator, current.version_id))
        if revived:
            remote.undelete(locator, marker)
            report.restored += 1
            return
    elif revived and remote.stat(locator) is None:
        report.lost.append(locator)
    report.deleted += 1
    report.deleted_bytes += current.byte_size
