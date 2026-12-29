"""Append-only audit log with a hash chain (server mode).

Recorded: sign-in and sign-out, every refused request, every change (POST), every download
and every read of the audit log. Never recorded: request or response bodies, data values,
cookies or tokens. Each event's hash covers its fields and the previous event's hash, so
editing or deleting an event breaks every later hash; ``verify_chain`` finds the first
break. The chain shows tampering; it does not prevent it (someone with write access to the
database can rewrite the whole chain), so export or forward the log if that matters.
"""

from __future__ import annotations

import datetime as dt
import hashlib
import json
import logging
import threading
from dataclasses import dataclass
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.orm import Session, sessionmaker

from axiom_api.observability import AUDIT_FAILURES
from axiom_api.persistence.db import session_scope, utcnow
from axiom_api.persistence.models import AuditEvent

GENESIS = "0" * 64
log = logging.getLogger(__name__)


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
            target={k: str(v)[:100] for k, v in (event.target or {}).items()},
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


@dataclass(frozen=True)
class ChainCheck:
    events: int
    ok: bool
    first_bad_seq: int | None


def verify_chain(session: Session) -> ChainCheck:
    prev, expected_seq, n = GENESIS, 1, 0
    for e in session.scalars(select(AuditEvent).order_by(AuditEvent.seq)).yield_per(1000):
        n += 1
        if e.seq != expected_seq or e.prev_hash != prev or e.hash != _digest(prev, _fields(e)):
            return ChainCheck(n, False, e.seq)
        prev, expected_seq = e.hash, e.seq + 1
    return ChainCheck(n, True, None)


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
