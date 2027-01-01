"""In-process operational metrics (ADR-027): database, object store and authentication.

Every API, runner and job process has its own registry. The API renders its own at
``/api/v1/metrics``; a runner copies a summary into its registration row (``fleet``), which
the API exports with a ``runner`` label. Labels hold fixed vocabularies only: statement
types, S3 operation names, outcome classes and error codes from Axiom's code. Never SQL
text, object keys, ids, addresses or user data.
"""

from __future__ import annotations

import logging
import time
from typing import Any

from sqlalchemy import Engine, event

from axiom_api.observability import Counter, Histogram

log = logging.getLogger("axiom.db")

FAST_BUCKETS = (0.001, 0.0025, 0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1.0, 2.5, 5.0, 10.0)

DB_QUERY_SECONDS = Histogram(
    "axiom_db_query_duration_seconds",
    "Time the metadata database took to run statements, by statement type (this process).",
    FAST_BUCKETS,
)
DB_ERRORS = Counter(
    "axiom_db_errors_total",
    "Metadata database errors by kind: unavailable, pool_timeout or other (this process).",
)
DB_SLOW_QUERIES = Counter(
    "axiom_db_slow_queries_total",
    "Statements slower than AXIOM_DB_SLOW_QUERY_MS, by statement type (this process).",
)
OBJECT_STORE_REQUESTS = Counter(
    "axiom_object_store_requests_total",
    "Object-store API calls by operation and outcome: ok, missing or error (this process).",
)
OBJECT_STORE_SECONDS = Histogram(
    "axiom_object_store_request_duration_seconds",
    "Time object-store API calls took, by operation (this process).",
    FAST_BUCKETS,
)
OBJECT_STORE_ERRORS = Counter(
    "axiom_object_store_errors_total",
    "Object-store operations that failed (unreachable, refused or unencrypted), by operation "
    "(this process).",
)
AUTH_FAILURES = Counter(
    "axiom_auth_failures_total",
    "Refused requests and sign-ins by kind (service_token, session, permission, sign_in) and "
    "reason (this process).",
)

STATEMENT_TYPES = frozenset(
    {"select", "insert", "update", "delete", "with", "begin", "commit", "rollback", "set"}
)
# Sign-in and access refusal codes from Axiom's own code; anything else is "other".
AUTH_REASONS = frozenset(
    {
        "unauthorized",
        "not_signed_in",
        "forbidden",
        "not_found",
        "session_expired",
        "cancelled",
        "provider_error",
        "expired",
        "wrong_browser",
        "not_allowed",
        "disabled",
        "sign_in_failed",
        "locked_out",
    }
)
_T0 = "axiom_statement_started"


def statement_type(statement: str) -> str:
    word = statement.lstrip()[:12].split(None, 1)
    kind = word[0].lower() if word else ""
    return kind if kind in STATEMENT_TYPES else "other"


def auth_failure(kind: str, reason: str) -> None:
    AUTH_FAILURES.inc(kind=kind, reason=reason if reason in AUTH_REASONS else "other")


def instrument_engine(engine: Engine, slow_ms: int) -> None:
    """Time every statement and count database errors. Slow statements are logged with
    their type and duration only: statement text can carry values."""

    @event.listens_for(engine, "before_cursor_execute")
    def _before(conn: Any, _cursor: Any, _stmt: str, _params: Any, _ctx: Any, _many: bool) -> None:
        conn.info.setdefault(_T0, []).append(time.perf_counter())

    @event.listens_for(engine, "after_cursor_execute")
    def _after(conn: Any, _cursor: Any, stmt: str, _params: Any, _ctx: Any, _many: bool) -> None:
        started = conn.info.get(_T0)
        if not started:
            return
        seconds = time.perf_counter() - started.pop()
        kind = statement_type(stmt)
        DB_QUERY_SECONDS.observe(seconds, statement=kind)
        if slow_ms and seconds * 1000 >= slow_ms:
            DB_SLOW_QUERIES.inc(statement=kind)
            log.warning(
                "slow database statement",
                extra={"fields": {"statement": kind, "duration_ms": round(seconds * 1000, 1)}},
            )

    @event.listens_for(engine, "handle_error")
    def _error(ctx: Any) -> None:
        from axiom_api.errors import database_unavailable  # noqa: PLC0415 - import cycle

        conn = ctx.connection
        if conn is not None and conn.info.get(_T0):
            conn.info[_T0].pop()
        exc = ctx.sqlalchemy_exception or ctx.original_exception
        DB_ERRORS.inc(kind="unavailable" if database_unavailable(exc) else "other")


def pool_lines(engine: Engine) -> list[str]:
    """Connection-pool use of this process's metadata engine (absent for pools without a
    fixed size)."""
    pool: Any = engine.pool
    try:
        size, in_use, idle = int(pool.size()), int(pool.checkedout()), int(pool.checkedin())
        overflow = int(getattr(pool, "_max_overflow", 0))
    except (AttributeError, TypeError):
        return []
    maximum = size + max(0, overflow)
    return [
        "# HELP axiom_db_pool_connections Metadata database connections of this process.",
        "# TYPE axiom_db_pool_connections gauge",
        f'axiom_db_pool_connections{{state="in_use"}} {in_use}',
        f'axiom_db_pool_connections{{state="idle"}} {idle}',
        "# HELP axiom_db_pool_max_connections Most connections this process's pool opens "
        "(pool size plus overflow).",
        "# TYPE axiom_db_pool_max_connections gauge",
        f"axiom_db_pool_max_connections {maximum}",
    ]


class InstrumentedClient:
    """Wraps a boto3 S3 client: every API call is timed and counted by operation (the
    method name, such as ``put_object``) and outcome. Arguments are never recorded."""

    _MISSING = frozenset({"404", "NoSuchKey", "NotFound", "NoSuchVersion"})

    def __init__(self, client: Any) -> None:
        self._client = client

    def __getattr__(self, name: str) -> Any:
        attr = getattr(self._client, name)
        if name.startswith("_") or not callable(attr) or name in ("get_paginator", "meta"):
            return attr

        def call(*args: Any, **kwargs: Any) -> Any:
            started = time.perf_counter()
            outcome = "error"
            try:
                result = attr(*args, **kwargs)
                outcome = "ok"
                return result
            except Exception as exc:
                code = str(getattr(exc, "response", {}).get("Error", {}).get("Code", ""))
                outcome = "missing" if code in self._MISSING else "error"
                raise
            finally:
                OBJECT_STORE_SECONDS.observe(time.perf_counter() - started, operation=name)
                OBJECT_STORE_REQUESTS.inc(operation=name, outcome=outcome)

        return call


def counter_values(counter: Counter) -> dict[str, float]:
    """A counter's samples keyed by their label values joined with '|' (for the runner's
    registration row)."""
    with counter._lock:
        items = list(counter._values.items())
    return {"|".join(v for _k, v in key): value for key, value in items}
