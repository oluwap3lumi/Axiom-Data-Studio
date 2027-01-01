"""Append-only audit log with a hash chain.

Recorded in server mode: sign-in, sign-out and lock-outs; every refused request; every change
(any method but GET); every download; every read of row data or document text
(``DATA_READ_ROUTES``); every read of the audit log. Recorded in both modes: every
``axiom-admin`` command that changes state or checks evidence, with the operating-system
user and host. Never recorded: request or response bodies, data values, cookies, tokens,
secrets or e-mail addresses. Target values under sensitive-looking names are masked.

Each event's hash is ``sha256(prev_hash + "\n" + canonical_json(fields))`` (``_digest``),
so editing an event changes its hash and deleting one breaks the next link.
``verify_chain`` reports every break. The chain shows tampering; it does not prevent it:
whoever can write the table can rewrite the whole chain. Signed checkpoints kept outside
the database (``axiom_api.audit_trail``, ADR-029) detect that.
"""

from __future__ import annotations

import datetime as dt
import hashlib
import json
import logging
import threading
from dataclasses import dataclass, field
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.orm import Session, sessionmaker

from axiom_api.observability import AUDIT_FAILURES
from axiom_api.persistence.db import session_scope, utcnow
from axiom_api.persistence.models import AuditEvent

GENESIS = "0" * 64
MAX_PROBLEMS = 100
log = logging.getLogger(__name__)

# ADR-029: JSON reads that return row values or document text are data access and audited
# like downloads. Aggregates (analysis results) and metadata reads are not.
DATA_READ_ROUTES = frozenset(
    {
        "GET /dataset-versions/{version_id}/preview",
        "GET /dataset-versions/{version_id}/profile",
        "GET /dataset-versions/{version_id}/scatter",
        "GET /node-runs/{node_run_id}/outputs/{port}/preview",
        "GET /documents/{document_id}",
        "GET /documents/{document_id}/annotations",
    }
)


def _digest(prev_hash: str, fields: dict[str, Any]) -> str:
    body = json.dumps(fields, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(f"{prev_hash}\n{body}".encode()).hexdigest()


def _fields(e: AuditEvent) -> dict[str, Any]:
    return {
        "seq": e.seq,
        "at": e.at.astimezone(dt.UTC).isoformat(timespec="microseconds"),
        "user_id": e.user_id,
        "action": e.action,
        "outcome": e.outcome,
        "status": e.status,
        "project_id": e.project_id,
        "target": e.target,
        "request_id": e.request_id,
    }


@dataclass(frozen=True)
class Event:
    action: str
    outcome: str
    status: int
    user_id: str | None = None
    project_id: str | None = None
    target: dict[str, Any] | None = None
    request_id: str | None = None


def _target(raw: dict[str, Any] | None) -> dict[str, str]:
    """At most 30 short string values; values under sensitive-looking names are masked."""
    from axiom_api.observability import mask_sensitive  # noqa: PLC0415 - import cycle

    items = dict(list((raw or {}).items())[:30])
    return {str(k)[:60]: str(v)[:100] for k, v in mask_sensitive(items).items()}


def cli_actor() -> dict[str, str]:
    """Who ran an ``axiom-admin`` command: the operating-system user and host names."""
    import getpass  # noqa: PLC0415
    import socket  # noqa: PLC0415

    try:
        operator = getpass.getuser()
    except (OSError, KeyError):
        operator = "unknown"
    return {"operator": operator[:60], "host": socket.gethostname()[:100]}


_CLI_STATUS = {"ok": 200, "partial": 200, "denied": 403}


def cli_event(
    action: str,
    outcome: str = "ok",
    target: dict[str, Any] | None = None,
    project_id: str | None = None,
) -> Event:
    """An ``axiom-admin`` event: ``admin <command>``, with the operator and host in the
    target. Status: 200 (ok, partial), 403 (denied), otherwise 500."""
    name = action if action.startswith("admin ") else f"admin {action}"
    return Event(
        action=name,
        outcome=outcome,
        status=_CLI_STATUS.get(outcome, 500),
        project_id=project_id,
        target={**(target or {}), **cli_actor()},
    )


def record(factory: sessionmaker[Session], event: Event) -> None:
    """Append one event in its own write transaction (serialised by the database's write lock)."""
    with session_scope(factory, write=True) as s:
        last = s.scalars(select(AuditEvent).order_by(AuditEvent.seq.desc()).limit(1)).first()
        row = AuditEvent(
            seq=(last.seq + 1) if last else 1,
            at=utcnow(),
            user_id=event.user_id,
            action=event.action[:160],
            outcome=event.outcome,
            status=event.status,
            project_id=event.project_id,
            target=_target(event.target),
            request_id=event.request_id,
            prev_hash=last.hash if last else GENESIS,
            hash="",
        )
        row.hash = _digest(row.prev_hash, _fields(row))
        s.add(row)


def record_safely(factory: sessionmaker[Session], event: Event) -> None:
    """``record`` for events written after the change itself committed: a failure is logged
    (action and request id only) rather than turning a completed change into an error."""
    try:
        record(factory, event)
    except Exception:
        AUDIT_FAILURES.inc()
        log.exception("audit event not written: %s (request %s)", event.action, event.request_id)


def event_record(e: AuditEvent) -> dict[str, Any]:
    """An event as exported (segments, ADR-029): its hashed fields plus both hashes."""
    return {**_fields(e), "prev_hash": e.prev_hash, "hash": e.hash}


def check_record(record: dict[str, Any]) -> bool:
    """Whether an exported event's ``hash`` matches its fields and ``prev_hash``."""
    fields = {k: record.get(k) for k in _FIELD_NAMES}
    return bool(record.get("hash") == _digest(str(record.get("prev_hash")), fields))


_FIELD_NAMES = (
    "seq",
    "at",
    "user_id",
    "action",
    "outcome",
    "status",
    "project_id",
    "target",
    "request_id",
)


@dataclass
class ChainCheck:
    """``ok`` is False if any problem was found. ``problems`` (at most ``MAX_PROBLEMS``)
    each have ``kind``:

    - ``modified``: an event's hash does not match its contents;
    - ``broken_link``: an event does not point at the previous event's hash (an event was
      replaced, or the order changed);
    - ``missing``: sequence numbers are skipped (events deleted);
    - ``missing_start``: the chain does not start at event 1, and no trusted checkpoint
      explains it (retention purge).

    ``first_bad_seq`` is the first event at which a problem was detected.
    """

    events: int
    ok: bool
    first_bad_seq: int | None
    first_seq: int | None = None
    last_seq: int | None = None
    last_hash: str = GENESIS
    problems: list[dict[str, Any]] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)


def verify_chain(session: Session, anchor: tuple[int, str] | None = None) -> ChainCheck:
    """Check every event. ``anchor`` (seq, hash): events up to ``seq`` were purged under a
    trusted checkpoint, so the chain must continue from that event's hash."""
    start_seq, start_hash = anchor if anchor else (0, GENESIS)
    prev, expected, n = start_hash, start_seq + 1, 0
    problems: list[dict[str, Any]] = []
    warnings: list[str] = []
    first_seq = last_seq = None
    last_at: dt.datetime | None = None

    def problem(kind: str, seq: int, detail: str) -> None:
        if len(problems) < MAX_PROBLEMS:
            problems.append({"kind": kind, "seq": seq, "detail": detail})

    for e in session.scalars(select(AuditEvent).order_by(AuditEvent.seq)).yield_per(1000):
        n += 1
        if first_seq is None:
            first_seq = e.seq
        gap = e.seq != expected
        if gap and n == 1 and anchor is None and e.seq > 1:
            problem("missing_start", e.seq, f"events 1 to {e.seq - 1} are not in the database")
        elif gap:
            problem("missing", e.seq, f"events {expected} to {e.seq - 1} are missing")
        elif e.prev_hash != prev:
            problem("broken_link", e.seq, "does not follow the previous event")
        if e.hash != _digest(e.prev_hash, _fields(e)):
            problem("modified", e.seq, "contents do not match the event's hash")
        at = e.at.astimezone(dt.UTC)
        if last_at is not None and at < last_at - dt.timedelta(seconds=5) and len(warnings) < 20:
            warnings.append(f"event {e.seq} is dated before event {e.seq - 1} (clock skew?)")
        prev, expected, last_seq, last_at = e.hash, e.seq + 1, e.seq, at
    first_bad = min((p["seq"] for p in problems), default=None)
    return ChainCheck(n, not problems, first_bad, first_seq, last_seq, prev, problems, warnings)


def count(session: Session) -> int:
    return session.scalar(select(func.count()).select_from(AuditEvent)) or 0


class Handoff:
    """Writes a request's audit event once the request's own database session has closed.

    A write request's session holds SQLite's write lock until FastAPI tears the dependency
    down, which can happen after the response has passed through the middleware. Whichever
    side finishes last (the middleware with the event, or the session teardown) records it.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._session_open = False
        self._event: Event | None = None

    def session_opened(self) -> None:
        with self._lock:
            self._session_open = True

    def session_closed(self) -> Event | None:
        with self._lock:
            self._session_open = False
            event, self._event = self._event, None
            return event

    def submit(self, event: Event) -> bool:
        """True if the caller should record ``event`` now; False if teardown will."""
        with self._lock:
            if self._session_open:
                self._event = event
                return False
            return True


def handoff(request_state: Any) -> Handoff:
    found = getattr(request_state, "audit_handoff", None)
    if found is None:
        found = Handoff()
        request_state.audit_handoff = found
    return found
