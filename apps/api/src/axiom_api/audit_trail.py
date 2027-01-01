"""ADR-029: signed audit checkpoints, the external write-once copy, verification and retention.

The hash chain in ``audit_events`` (``axiom_api.auth.audit``) shows that an event was changed
or removed. It cannot show that the *whole* chain was replaced or its newest part cut off:
someone who can write the table can recompute every hash. Checkpoints close that gap:

* ``create_checkpoint`` signs (checkpoint n, the newest event's seq and hash, the segment of
  events since checkpoint n-1, the hash of checkpoint n-1). The key
  (``AXIOM_AUDIT_SIGNING_KEY``) lives only where ``axiom-admin audit-checkpoint`` runs, never
  on API or runner hosts. Each checkpoint is stored in ``audit_checkpoints``, which is
  append-only.
* ``sync_external`` copies every checkpoint, and its segment of events, to a separate S3
  bucket under Object Lock (``AXIOM_AUDIT_S3_*``). There nobody can change or delete them
  until the lock expires. Copies are never replaced.
* ``verify`` checks, in order:
  - the chain;
  - every checkpoint's signature and links;
  - that the events at checkpoint positions still have the signed hashes (else history was
    rewritten, or the chain truncated);
  - optionally, that each external segment matches its checkpoint and the database.

  ``verify_archive`` does the same for an exported directory, with no database.

Segments are JSON Lines: one event per line, in ``axiom_api.auth.audit.event_record`` form,
serialised as ``json.dumps(record, sort_keys=True, separators=(",", ":"))``. Checkpoints are
Axiom signature envelopes (``axiom-signature/1``). ``scripts/audit_verify_standalone.py``
verifies an exported archive with nothing but ``cryptography``.
"""

from __future__ import annotations

import datetime as dt
import hashlib
import json
import os
import re
from collections.abc import Iterator
from pathlib import Path
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, sessionmaker

from axiom_api import signing
from axiom_api.auth import audit
from axiom_api.persistence.db import session_scope, utcnow
from axiom_api.persistence.models import AuditCheckpoint, AuditEvent
from axiom_api.settings import Settings
from axiom_engine.errors import EngineError

SUBJECT = "audit-checkpoint"
CHECKPOINTS = "checkpoints/"
SEGMENTS = "segments/"
CHECKPOINT_RE = re.compile(r"^checkpoints/(\d{10})\.json$")
SEGMENT_RE = re.compile(r"^segments/(\d{12})-(\d{12})\.jsonl$")
MAX_CHECKPOINT_BYTES = 64 * 1024


def checkpoint_name(n: int) -> str:
    return f"{CHECKPOINTS}{n:010d}.json"


def segment_name(first: int, last: int) -> str:
    return f"{SEGMENTS}{first:012d}-{last:012d}.jsonl"


def envelope_sha256(envelope: dict[str, Any]) -> str:
    return hashlib.sha256(signing.canonical(envelope)).hexdigest()


def _line(record: dict[str, Any]) -> bytes:
    return json.dumps(record, sort_keys=True, separators=(",", ":")).encode() + b"\n"


# -- keys --------------------------------------------------------------------------------------
def load_audit_signer(settings: Settings) -> signing.Signer:
    """The checkpoint key. Server mode requires ``AXIOM_AUDIT_SIGNING_KEY``. Local mode may
    fall back to the deployment key: one user, one machine, no separate trust boundary."""
    if settings.audit_signing_key:
        seed = signing._unb64(settings.audit_signing_key, "audit signing key")
        signer = signing._from_seed(seed, "AXIOM_AUDIT_SIGNING_KEY")
    elif settings.server_mode:
        raise EngineError(
            "audit_key_missing",
            "Set AXIOM_AUDIT_SIGNING_KEY on the host that runs audit-checkpoint (never on the "
            "API or runner hosts); create it with `axiom-admin keygen signing`.",
        )
    else:
        signer = signing.load_signer(settings)
    if signer.key_id in settings.signing_revoked_keys:
        raise EngineError("signing_key_revoked", "The audit signing key is revoked.")
    return signer


def trusted_keys(settings: Settings, extra: list[str] | None = None) -> signing.TrustedKeys:
    """Keys whose checkpoints count: ``AXIOM_AUDIT_TRUSTED_KEYS``, the configured audit key,
    ``--public-key``; in local mode with no audit key configured, the deployment's keys. The
    API's signing key is *not* trusted in server mode: whoever holds it must not be able to
    sign away a rewritten audit trail."""
    out = signing.TrustedKeys()
    out.revoked = frozenset(settings.signing_revoked_keys)
    texts = [*settings.audit_trusted_keys, *(extra or [])]
    if settings.audit_signing_key:
        texts.append(load_audit_signer(settings).public_b64)
    elif not settings.server_mode and not settings.audit_trusted_keys:
        out.update(signing.trusted_keys(settings))  # local mode with no audit key at all
    for text in texts:
        raw = signing._unb64(text, "public key")
        if len(raw) != 32:
            raise EngineError("signing_key_invalid", "An Ed25519 public key has 32 bytes.")
        kid = signing.key_id(raw)
        if kid not in out.revoked:
            out[kid] = raw
    return out


# -- checkpoints -------------------------------------------------------------------------------
def _latest(session: Session) -> AuditCheckpoint | None:
    return session.scalars(
        select(AuditCheckpoint).order_by(AuditCheckpoint.seq.desc()).limit(1)
    ).first()


def _events(session: Session, first: int, last: int) -> Iterator[AuditEvent]:
    yield from session.scalars(
        select(AuditEvent)
        .where(AuditEvent.seq >= first, AuditEvent.seq <= last)
        .order_by(AuditEvent.seq)
    ).yield_per(1000)


def write_segment(
    session: Session, first: int, last: int, prev_hash: str, dest: Path
) -> dict[str, Any]:
    """Write events ``first``..``last`` to ``dest``, checking as it goes that they are
    complete and intact and continue from ``prev_hash``. Raises ``audit_chain_broken``."""
    h = hashlib.sha256()
    expected, prev, n, size = first, prev_hash, 0, 0
    with dest.open("xb") as fh:
        for e in _events(session, first, last):
            record = audit.event_record(e)
            if e.seq != expected or e.prev_hash != prev or not audit.check_record(record):
                raise EngineError(
                    "audit_chain_broken",
                    f"The audit chain is broken at event {e.seq}; run audit-verify. Nothing "
                    "was signed.",
                )
            line = _line(record)
            fh.write(line)
            h.update(line)
            size += len(line)
            prev, expected, n = e.hash, e.seq + 1, n + 1
    if expected != last + 1:
        raise EngineError(
            "audit_chain_broken", f"Audit events {expected} to {last} are missing; nothing signed."
        )
    return {
        "name": segment_name(first, last),
        "first_seq": first,
        "last_seq": last,
        "events": n,
        "sha256": h.hexdigest(),
        "bytes": size,
        "last_hash": prev,
    }


def create_checkpoint(
    settings: Settings, factory: sessionmaker[Session], signer: signing.Signer, work: Path
) -> dict[str, Any] | None:
    """Sign the chain's current head. None if there are no events since the last checkpoint.

    The events are read in a read transaction; they are append-only, so the signed range
    cannot change afterwards. The checkpoint row is inserted in a short write transaction;
    a concurrent run that took the same number first makes this one fail (``audit_conflict``).
    """
    trusted = trusted_keys(settings)
    with session_scope(factory, write=False) as s:
        last_cp = _latest(s)
        head = s.scalars(select(AuditEvent).order_by(AuditEvent.seq.desc()).limit(1)).first()
        if head is None:
            return None
        if last_cp is None:
            first_event = s.scalar(select(func.min(AuditEvent.seq)))
            if first_event != 1:
                raise EngineError(
                    "audit_chain_broken", "The audit chain does not start at event 1."
                )
            start, prev_hash, previous = 1, audit.GENESIS, None
        else:
            verdict = signing.verify_envelope(last_cp.envelope, trusted)
            at_cp = s.get(AuditEvent, last_cp.event_seq)
            if not verdict.ok:
                raise EngineError(
                    "audit_checkpoint_untrusted",
                    f"Checkpoint {last_cp.seq} is not signed by a trusted audit key "
                    f"({verdict.reason}); run audit-verify.",
                )
            if at_cp is not None and at_cp.hash != last_cp.event_hash:
                raise EngineError(
                    "audit_chain_broken",
                    f"Event {last_cp.event_seq} no longer matches checkpoint {last_cp.seq}.",
                )
            if head.seq == last_cp.event_seq:
                return None
            start, prev_hash = last_cp.event_seq + 1, last_cp.event_hash
            previous = {"checkpoint": last_cp.seq, "sha256": envelope_sha256(last_cp.envelope)}
        n = (last_cp.seq if last_cp else 0) + 1
        segment = write_segment(s, start, head.seq, prev_hash, work / f"segment-{n}.jsonl")
        head_at = head.at.astimezone(dt.UTC).isoformat(timespec="microseconds")
        head_seq, head_hash = head.seq, head.hash
    statement = {
        "subject": SUBJECT,
        "checkpoint": n,
        "event_seq": head_seq,
        "event_hash": head_hash,
        "event_at": head_at,
        "segment": {k: v for k, v in segment.items() if k != "last_hash"},
        "previous": previous,
    }
    envelope = signer.sign(statement)
    try:
        with session_scope(factory) as s:
            s.add(
                AuditCheckpoint(
                    seq=n,
                    at=utcnow(),
                    event_seq=head_seq,
                    event_hash=head_hash,
                    envelope=envelope,
                )
            )
    except IntegrityError as exc:
        raise EngineError(
            "audit_conflict", f"Checkpoint {n} was created by another run; try again."
        ) from exc
    return {
        "checkpoint": n,
        "event_seq": head_seq,
        "events": segment["events"],
        "segment_sha256": segment["sha256"],
        "key_id": signer.key_id,
    }


# -- external copy -----------------------------------------------------------------------------
def sync_external(factory: sessionmaker[Session], offsite: Any, work: Path) -> dict[str, Any]:
    """Copy every checkpoint (and its segment) that the external bucket does not have yet.
    Segments are regenerated from the database and must hash as signed; a mismatch stops the
    copy (the database no longer matches what was signed)."""
    present = set(offsite.list_keys(""))
    copied: list[int] = []
    with session_scope(factory, write=False) as s:
        rows = list(s.scalars(select(AuditCheckpoint).order_by(AuditCheckpoint.seq)))
        for row in rows:
            st = row.envelope.get("statement", {})
            seg = st.get("segment") or {}
            name = checkpoint_name(row.seq)
            if name in present and seg.get("name") in present:
                continue
            if seg.get("name") not in present:
                path = work / f"sync-{row.seq}.jsonl"
                path.unlink(missing_ok=True)
                prev = _prev_hash(s, int(seg["first_seq"]))
                got = write_segment(s, int(seg["first_seq"]), int(seg["last_seq"]), prev, path)
                if got["sha256"] != seg.get("sha256"):
                    raise EngineError(
                        "audit_chain_broken",
                        f"The events of checkpoint {row.seq} no longer hash as signed.",
                    )
                offsite.put_file(path, str(seg["name"]))
            if name not in present:
                path = work / f"checkpoint-{row.seq}.json"
                path.unlink(missing_ok=True)
                path.write_bytes(signing.canonical(row.envelope))
                offsite.put_file(path, name)
            copied.append(row.seq)
    return {"copied": copied, "checkpoints": len(rows)}


def _prev_hash(session: Session, first: int) -> str:
    if first == 1:
        return audit.GENESIS
    before = session.get(AuditEvent, first - 1)
    if before is not None:
        return before.hash
    cp = session.scalars(
        select(AuditCheckpoint).where(AuditCheckpoint.event_seq == first - 1)
    ).first()
    if cp is None:
        raise EngineError("audit_chain_broken", f"Event {first - 1} is missing.")
    return cp.event_hash


def _read_external_checkpoints(offsite: Any, work: Path) -> dict[int, dict[str, Any]]:
    out: dict[int, dict[str, Any]] = {}
    for name in offsite.list_keys(CHECKPOINTS):
        m = CHECKPOINT_RE.match(name)
        if not m:
            continue
        dest = work / f"ext-{m.group(1)}.json"
        dest.unlink(missing_ok=True)
        offsite.get_file(name, dest)
        out[int(m.group(1))] = _load_envelope(dest)
    return out


def _load_envelope(path: Path) -> dict[str, Any]:
    if path.stat().st_size > MAX_CHECKPOINT_BYTES:
        raise EngineError("audit_checkpoint_invalid", f"{path.name} is too large.")
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except ValueError as exc:
        raise EngineError("audit_checkpoint_invalid", f"{path.name} is not JSON.") from exc
    if not isinstance(data, dict):
        raise EngineError("audit_checkpoint_invalid", f"{path.name} is not a checkpoint.")
    return data


# -- verification ------------------------------------------------------------------------------
class _Report:
    def __init__(self) -> None:
        self.problems: list[dict[str, Any]] = []
        self.warnings: list[str] = []

    def problem(self, kind: str, detail: str, seq: int | None = None) -> None:
        if len(self.problems) < audit.MAX_PROBLEMS:
            self.problems.append({"kind": kind, "seq": seq, "detail": detail})


def _check_envelopes(
    envelopes: dict[int, dict[str, Any]], trusted: signing.TrustedKeys, rep: _Report, where: str
) -> dict[int, dict[str, Any]]:
    """Statements of the checkpoints that are valid, trusted and correctly linked."""
    good: dict[int, dict[str, Any]] = {}
    prev_sha: str | None = None
    prev_n = 0
    for n in sorted(envelopes):
        env = envelopes[n]
        verdict = signing.verify_envelope(env, trusted)
        st = verdict.statement or {}
        if not verdict.valid:
            rep.problem("checkpoint_invalid", f"{where} checkpoint {n}: {verdict.reason}")
            prev_sha, prev_n = None, n
            continue
        if not verdict.trusted:
            rep.problem("checkpoint_untrusted", f"{where} checkpoint {n}: {verdict.reason}")
            prev_sha, prev_n = None, n
            continue
        if st.get("subject") != SUBJECT or st.get("checkpoint") != n:
            rep.problem("checkpoint_invalid", f"{where} checkpoint {n} describes something else")
            continue
        if n != prev_n + 1:
            rep.problem(
                "checkpoint_missing", f"{where} checkpoints {prev_n + 1} to {n - 1} missing"
            )
        previous = st.get("previous")
        if n == 1 and previous is not None:
            rep.problem("checkpoint_invalid", f"{where} checkpoint 1 names a predecessor")
        elif (
            n > 1
            and prev_sha is not None
            and prev_n == n - 1
            and (not isinstance(previous, dict) or previous.get("sha256") != prev_sha)
        ):
            rep.problem(
                "checkpoint_mismatch",
                f"{where} checkpoint {n} does not follow checkpoint {n - 1}",
            )
        good[n] = st
        prev_sha, prev_n = envelope_sha256(env), n
    return good


def _check_positions(
    session: Session,
    statements: dict[int, dict[str, Any]],
    span: tuple[int | None, int | None],
    rep: _Report,
    where: str,
) -> None:
    """Each signed (event_seq, event_hash) must still be in the chain, unless purged.
    ``span``: the chain's first and last event."""
    first_seq, last_seq = span
    for n, st in sorted(statements.items()):
        seq, want = int(st["event_seq"]), st.get("event_hash")
        if last_seq is None or seq > last_seq:
            rep.problem(
                "truncated",
                f"{where} checkpoint {n} covers event {seq}, but the chain ends at "
                f"{last_seq or 'nothing'}: newer events were removed or the chain replaced",
                seq,
            )
            continue
        if first_seq is not None and seq < first_seq:
            continue  # purged under retention; the anchor check covers the boundary
        event = session.get(AuditEvent, seq)
        if event is not None and event.hash != want:
            rep.problem(
                "history_rewritten",
                f"event {seq} differs from {where} checkpoint {n}: the chain was rewritten",
                seq,
            )


def _anchor(session: Session, statements: dict[int, dict[str, Any]]) -> tuple[int, str] | None:
    first = session.scalar(select(func.min(AuditEvent.seq)))
    if first is None or first == 1:
        return None
    for st in statements.values():
        if int(st["event_seq"]) == first - 1:
            return first - 1, str(st["event_hash"])
    return None


def chain_check(session: Session) -> audit.ChainCheck:
    """The chain alone, anchored at a checkpoint row if old events were purged (the anchor
    must still match the first event's link). Signatures are ``verify``'s job: this is the
    integrity check ``recovery-check`` runs, which has no audit keys."""
    first = session.scalar(select(func.min(AuditEvent.seq)))
    anchor = None
    if first is not None and first > 1:
        cp = session.scalars(
            select(AuditCheckpoint).where(AuditCheckpoint.event_seq == first - 1)
        ).first()
        anchor = (cp.event_seq, cp.event_hash) if cp else None
    return audit.verify_chain(session, anchor)


def verify(
    settings: Settings,
    session: Session,
    trusted: signing.TrustedKeys,
    *,
    offsite: Any = None,
    segments: bool = False,
    work: Path,
) -> dict[str, Any]:
    rep = _Report()
    rows = list(session.scalars(select(AuditCheckpoint).order_by(AuditCheckpoint.seq)))
    db_envs = {r.seq: r.envelope for r in rows}
    db_good = _check_envelopes(db_envs, trusted, rep, "database")
    for r in rows:
        st = db_good.get(r.seq)
        if st and (st.get("event_seq") != r.event_seq or st.get("event_hash") != r.event_hash):
            rep.problem("checkpoint_mismatch", f"checkpoint row {r.seq} differs from its signature")
    ext_good: dict[int, dict[str, Any]] = {}
    ext_envs: dict[int, dict[str, Any]] = {}
    if offsite is not None:
        ext_envs = _read_external_checkpoints(offsite, work)
        ext_good = _check_envelopes(ext_envs, trusted, rep, "external")
        for n, env in ext_envs.items():
            if n not in db_envs:
                rep.problem(
                    "checkpoint_deleted",
                    f"external checkpoint {n} is not in the database (deleted, or the database "
                    "was replaced or restored from an older backup)",
                )
            elif envelope_sha256(db_envs[n]) != envelope_sha256(env):
                rep.problem("checkpoint_mismatch", f"checkpoint {n} differs from its external copy")
        missing = sorted(set(db_envs) - set(ext_envs))
        if missing:
            rep.warnings.append(
                f"{len(missing)} checkpoint(s) not yet copied externally (from {missing[0]}): "
                "run audit-checkpoint"
            )
    statements = {**db_good, **ext_good}
    anchor = _anchor(session, statements)
    chain = audit.verify_chain(session, anchor)
    rep.problems[:0] = chain.problems  # chain problems first
    rep.warnings += chain.warnings
    _check_positions(session, db_good, (chain.first_seq, chain.last_seq), rep, "database")
    if ext_good:
        _check_positions(session, ext_good, (chain.first_seq, chain.last_seq), rep, "external")
    checked_segments = 0
    if segments and offsite is not None:
        checked_segments = _check_external_segments(session, offsite, ext_good, work, rep)
    latest_n = max(statements, default=None)
    latest = statements[latest_n] if latest_n else None
    return {
        "ok": not rep.problems,
        "events": chain.events,
        "first_seq": chain.first_seq,
        "last_seq": chain.last_seq,
        "last_hash": chain.last_hash,
        "first_bad_seq": chain.first_bad_seq,
        "anchored_at": anchor[0] if anchor else None,
        "checkpoints": {
            "database": len(rows),
            "external": len(ext_envs) if offsite is not None else None,
            "latest": latest_n,
            "latest_signed_at": latest.get("signed_at") if latest else None,
            "events_since_latest": (chain.last_seq or 0) - int(latest["event_seq"])
            if latest and chain.last_seq
            else chain.events,
        },
        "segments_checked": checked_segments,
        "problems": rep.problems[: audit.MAX_PROBLEMS],
        "warnings": rep.warnings,
    }


def _check_external_segments(
    session: Session,
    offsite: Any,
    statements: dict[int, dict[str, Any]],
    work: Path,
    rep: _Report,
) -> int:
    n_checked = 0
    for n, st in sorted(statements.items()):
        seg = st.get("segment") or {}
        dest = work / f"seg-{n}.jsonl"
        dest.unlink(missing_ok=True)
        try:
            offsite.get_file(str(seg.get("name")), dest)
        except EngineError as exc:
            rep.problem("segment_missing", f"segment of checkpoint {n}: {exc.code}")
            continue
        for record in _segment_records(dest, seg, rep, n):
            event = session.get(AuditEvent, int(record["seq"]))
            if event is not None and event.hash != record["hash"]:
                rep.problem(
                    "history_rewritten",
                    f"event {record['seq']} differs from the external copy",
                    int(record["seq"]),
                )
        n_checked += 1
    return n_checked


def _segment_records(path: Path, seg: dict[str, Any], rep: _Report, n: int) -> list[dict[str, Any]]:
    """The records of a downloaded or exported segment, if it is exactly what was signed."""
    data = path.read_bytes()
    if hashlib.sha256(data).hexdigest() != seg.get("sha256"):
        rep.problem("segment_corrupt", f"segment of checkpoint {n} does not match its signature")
        return []
    records = [json.loads(line) for line in data.splitlines() if line]
    return [r for r in records if isinstance(r, dict)]


def verify_archive(directory: Path, trusted: signing.TrustedKeys) -> dict[str, Any]:
    """An exported archive (``checkpoints/`` and ``segments/``), without any database: every
    checkpoint signed and linked, every segment as signed, the events inside chained from
    event 1 and ending at each checkpoint's signed hash."""
    rep = _Report()
    envs: dict[int, dict[str, Any]] = {}
    for path in sorted((directory / "checkpoints").glob("*.json")):
        m = CHECKPOINT_RE.match(f"checkpoints/{path.name}")
        if m:
            envs[int(m.group(1))] = _load_envelope(path)
    good = _check_envelopes(envs, trusted, rep, "archive")
    prev, expected, events = audit.GENESIS, 1, 0
    for n, st in sorted(good.items()):
        seg = st.get("segment") or {}
        path = directory / str(seg.get("name", ""))
        if not path.is_file() or not SEGMENT_RE.match(str(seg.get("name", ""))):
            rep.problem("segment_missing", f"segment of checkpoint {n} is not in the archive")
            continue
        for r in _segment_records(path, seg, rep, n):
            seq = int(r.get("seq", -1))
            if seq != expected:
                rep.problem("missing", f"events {expected} to {seq - 1} are missing", seq)
            elif r.get("prev_hash") != prev:
                rep.problem("broken_link", "does not follow the previous event", seq)
            if not audit.check_record(r):
                rep.problem("modified", "contents do not match the event's hash", seq)
            prev, expected, events = str(r.get("hash")), seq + 1, events + 1
        if prev != st.get("event_hash") or expected != int(st["event_seq"]) + 1:
            rep.problem("checkpoint_mismatch", f"the events do not end at checkpoint {n}")
    return {
        "ok": not rep.problems and bool(good),
        "checkpoints": len(envs),
        "trusted_checkpoints": len(good),
        "events": events,
        "last_seq": expected - 1,
        "last_hash": prev,
        "problems": rep.problems
        if good or rep.problems
        else [{"kind": "empty", "seq": None, "detail": "no checkpoints in the archive"}],
        "warnings": rep.warnings,
    }


# -- export and retention ----------------------------------------------------------------------
def export(
    factory: sessionmaker[Session], offsite: Any, directory: Path, work: Path
) -> dict[str, Any]:
    """Write checkpoints and segments to a new directory (0700, files 0600): from the
    external copy if configured (the evidence), else regenerated from the database."""
    if directory.exists():
        raise EngineError("export_exists", "Choose a directory that does not exist yet.")
    directory.mkdir(parents=True, mode=0o700)
    (directory / "checkpoints").mkdir(mode=0o700)
    (directory / "segments").mkdir(mode=0o700)
    files = 0
    if offsite is not None:
        for name in offsite.list_keys(""):
            if CHECKPOINT_RE.match(name) or SEGMENT_RE.match(name):
                offsite.get_file(name, directory / name)
                files += 1
    else:
        with session_scope(factory, write=False) as s:
            for row in s.scalars(select(AuditCheckpoint).order_by(AuditCheckpoint.seq)):
                seg = row.envelope.get("statement", {}).get("segment") or {}
                first, last = int(seg["first_seq"]), int(seg["last_seq"])
                write_segment(s, first, last, _prev_hash(s, first), directory / str(seg["name"]))
                (directory / checkpoint_name(row.seq)).write_bytes(signing.canonical(row.envelope))
                files += 2
    for path in directory.rglob("*"):
        if path.is_file():
            os.chmod(path, 0o600)
    return {
        "directory": str(directory),
        "files": files,
        "source": "external" if offsite else "database",
    }


def purge_plan(
    session: Session,
    offsite: Any,
    trusted: signing.TrustedKeys,
    days: int,
    now: dt.datetime | None = None,
) -> dict[str, Any]:
    """The newest checkpoint whose events are all older than ``days`` and whose checkpoint
    and segment are stored externally: events up to it may be removed."""
    cutoff = (now or dt.datetime.now(dt.UTC)) - dt.timedelta(days=days)
    rows = list(session.scalars(select(AuditCheckpoint).order_by(AuditCheckpoint.seq)))
    present = set(offsite.list_keys(""))
    boundary: dict[str, Any] | None = None
    for row in rows:
        verdict = signing.verify_envelope(row.envelope, trusted)
        st = verdict.statement or {}
        at = dt.datetime.fromisoformat(str(st.get("event_at")))
        seg = st.get("segment") or {}
        stored = checkpoint_name(row.seq) in present and seg.get("name") in present
        if not (verdict.ok and stored and at < cutoff):
            break
        boundary = {"checkpoint": row.seq, "event_seq": row.event_seq, "event_at": st["event_at"]}
    first = session.scalar(select(func.min(AuditEvent.seq)))
    return {
        "cutoff": cutoff.isoformat(timespec="seconds"),
        "first_event": first,
        "purge_through": boundary,
        "events": max(0, int(boundary["event_seq"]) - int(first or 0) + 1)
        if boundary and first
        else 0,
    }


def purge(engine: Any, through_seq: int) -> int:
    """Delete events up to ``through_seq`` with the owner's connection: the only delete the
    append-only triggers allow. PostgreSQL: a transaction-local setting the trigger checks;
    SQLite: the trigger is dropped and re-created inside the same transaction."""
    from sqlalchemy import text  # noqa: PLC0415

    delete = text("DELETE FROM audit_events WHERE seq <= :s")
    with engine.begin() as conn:
        if engine.dialect.name == "postgresql":
            conn.exec_driver_sql("SET LOCAL axiom.audit_purge = 'on'")
            result = conn.execute(delete, {"s": through_seq})
        else:
            trigger = conn.exec_driver_sql(
                "SELECT sql FROM sqlite_master WHERE type = 'trigger' "
                "AND name = 'audit_events_no_delete'"
            ).scalar()
            if not trigger:
                raise EngineError("audit_unprotected", "The append-only trigger is missing.")
            conn.exec_driver_sql("DROP TRIGGER audit_events_no_delete")
            result = conn.execute(delete, {"s": through_seq})
            conn.exec_driver_sql(str(trigger))  # exactly as the migration created it
    return int(result.rowcount or 0)
