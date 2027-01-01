"""ADR-028: check a deployment after a restore (``axiom-admin recovery-check``).

A restore is verified, not assumed. :func:`check_deployment` reads the deployment as the
application would and reports every problem it finds:

* the schema is at this release's revision;
* every foreign key resolves (PostgreSQL enforces them; a SQLite file restored from elsewhere
  may not have), counted per constraint;
* the audit hash chain verifies;
* every artifact's content is present and matches its content address and recorded size:
  ``full`` reads every object and hashes it, ``head`` compares the object store's recorded
  sha256 and size (cheaper, but trusts the provider's metadata), ``none`` skips objects;
* after a restore, the row counts equal the backup manifest's counts.

:func:`audit` appends an ``admin ...`` event to the deployment's audit log, so backups,
restores, verification, off-site copies and pruning leave a tamper-evident record.
"""

from __future__ import annotations

import getpass
import logging
import socket
from pathlib import Path
from typing import Any

from sqlalchemy import Connection, and_, func, literal, select

from axiom_api.backup import BLOB_RE, COUNT_TABLES
from axiom_api.objectstore import remote_for
from axiom_api.persistence.db import engine_for, make_session_factory, session_scope
from axiom_api.persistence.migrate import current_revision, head_revision
from axiom_api.persistence.models import Artifact, Base
from axiom_api.settings import Settings
from axiom_engine.errors import EngineError
from axiom_engine.storage.local import LocalArtifactStore, sha256_file

log = logging.getLogger("axiom.recovery")
OBJECT_MODES = ("full", "head", "none")
_EXAMPLES = 5


def _orphans(conn: Connection) -> dict[str, int]:
    """Rows whose foreign key points at no row, per ``table.columns -> parent``."""
    out: dict[str, int] = {}
    for table in Base.metadata.sorted_tables:
        for fk in table.foreign_key_constraints:
            parent = fk.referred_table.alias("parent_row")
            pairs = [(el.parent, parent.c[el.column.name]) for el in fk.elements]
            present = and_(*[c.isnot(None) for c, _ in pairs])
            match = and_(*[pc == c for c, pc in pairs])
            missing = ~select(literal(1)).select_from(parent).where(match).exists()
            n = conn.scalar(select(func.count()).select_from(table).where(present, missing)) or 0
            if n:
                cols = ",".join(c.name for c, _ in pairs)
                out[f"{table.name}.{cols} -> {fk.referred_table.name}"] = int(n)
    return out


def _counts(conn: Connection) -> dict[str, int]:
    tables = Base.metadata.tables
    return {
        name: int(conn.scalar(select(func.count()).select_from(tables[name])) or 0)
        for name in COUNT_TABLES
        if name in tables
    }


def _check_objects(
    settings: Settings, artifacts: list[tuple[str, str, int]], mode: str
) -> dict[str, Any]:
    report: dict[str, Any] = {"mode": mode, "checked": 0, "bytes": 0, "missing": 0, "corrupt": 0}
    if mode == "none":
        return report
    remote = remote_for(settings)
    store = LocalArtifactStore(settings.home, remote)
    bad: list[str] = []
    for locator, digest, size in artifacts:
        m = BLOB_RE.match(locator)
        expected = m.group(1) + m.group(2) if m else ""
        if not m or digest != f"sha256:{expected}":
            report["corrupt"] += 1
            bad.append(locator)
            continue
        found: tuple[str | None, int] | None
        try:
            if remote is not None and mode == "head":
                found = remote.describe(locator)
            elif remote is not None:
                staging = store.new_staging_dir()  # hash a fresh download, not the cache
                try:
                    target = staging / "check.bin"
                    remote.fetch(locator, target)
                    found = sha256_file(target)
                finally:
                    store.remove_staging_dir(staging)
            else:
                path = settings.home / locator
                found = sha256_file(path) if path.is_file() else None
        except EngineError as exc:
            if exc.code != "artifact_missing":
                raise
            found = None
        report["checked"] += 1
        if found is None:
            report["missing"] += 1
            bad.append(locator)
        elif found != (expected, size):
            report["corrupt"] += 1
            bad.append(locator)
        else:
            report["bytes"] += size
    report["examples"] = bad[:_EXAMPLES]
    return report


def check_deployment(
    settings: Settings,
    *,
    expected_counts: dict[str, int] | None = None,
    objects: str = "full",
) -> dict[str, Any]:
    """Every check above; ``ok`` only if nothing was found. Never modifies the deployment."""
    from axiom_api.auth.audit import verify_chain  # noqa: PLC0415

    if objects not in OBJECT_MODES:
        raise EngineError("invalid_option", f"objects must be one of {', '.join(OBJECT_MODES)}")
    if not settings.database_url and not settings.database_path.is_file():
        raise EngineError("no_workspace", "No Axiom metadata database found in the workspace.")
    problems: list[str] = []
    engine = engine_for(settings, "admin")
    try:
        revision = current_revision(engine)
        head = head_revision()
        with engine.connect() as conn:
            counts = _counts(conn)
            orphans = _orphans(conn)
            artifacts = [
                (str(r[0]), str(r[1]), int(r[2]))
                for r in conn.execute(
                    select(Artifact.locator, Artifact.digest, func.max(Artifact.byte_size))
                    .group_by(Artifact.locator, Artifact.digest)
                    .order_by(Artifact.locator)
                )
            ]
        with session_scope(make_session_factory(engine), write=False) as s:
            chain = verify_chain(s)
    finally:
        engine.dispose()
    if revision != head:
        problems.append(f"schema is at revision {revision or 'none'}, not {head}")
    for where, n in orphans.items():
        problems.append(f"{n} row(s) in {where} reference a missing row")
    if not chain.ok:
        problems.append(f"audit chain broken at event {chain.first_bad_seq}")
    mismatched: dict[str, dict[str, int]] = {}
    for table, want in (expected_counts or {}).items():
        have = counts.get(table, 0)
        if have != int(want):
            mismatched[table] = {"expected": int(want), "found": have}
    if mismatched:
        problems.append("row counts differ from the backup: " + ", ".join(sorted(mismatched)))
    object_report = _check_objects(settings, artifacts, objects)
    if object_report["missing"]:
        problems.append(f"{object_report['missing']} artifact object(s) missing")
    if object_report["corrupt"]:
        problems.append(
            f"{object_report['corrupt']} artifact object(s) do not match their checksum"
        )
    return {
        "ok": not problems,
        "problems": problems,
        "schema_revision": revision,
        "required_revision": head,
        "counts": counts,
        "count_mismatches": mismatched,
        "foreign_key_orphans": orphans,
        "audit_chain": {"events": chain.events, "ok": chain.ok},
        "objects": object_report,
    }


def audit(settings: Settings, action: str, ok: bool, target: dict[str, Any]) -> bool:
    """Append an audit event for an administrative backup operation; False (and a log line)
    if there is no database or it cannot be written. The operation's own result stands."""
    from axiom_api.auth.audit import Event, record  # noqa: PLC0415

    if not settings.database_url and not Path(settings.database_path).is_file():
        return False
    try:
        operator = getpass.getuser()
    except (OSError, KeyError):
        operator = "unknown"
    engine = engine_for(settings, "admin")
    try:
        record(
            make_session_factory(engine),
            Event(
                action=action,
                outcome="ok" if ok else "failed",
                status=200 if ok else 500,
                target={**target, "operator": operator, "host": socket.gethostname()},
            ),
        )
        return True
    except Exception:  # noqa: BLE001 - reported, never turns a finished operation into an error
        log.warning("audit event not written: %s", action)
        return False
    finally:
        engine.dispose()
