"""Operator endpoints: liveness, readiness and Prometheus metrics. See ADR-017 and ADR-027.

* ``GET /live``: 200 while the process serves requests. Checks nothing else, so a database
  outage does not make an orchestrator restart healthy API processes.
* ``GET /ready``: 200 when every required dependency answers within
  ``AXIOM_READY_TIMEOUT_S``: the metadata database, its schema at this version's migration
  head, object storage (if configured) and the signing key. 503 with the names of failed
  checks otherwise. ``dependencies`` adds each check's latency and the runners (reported,
  not required: the API serves reads without them). No secrets, paths or error text.
* ``GET /metrics``: Prometheus text format, only with ``Authorization: Bearer
  <AXIOM_METRICS_TOKEN>``. Without a configured token the endpoint answers 404, the same as
  a wrong token, so its existence is not revealed. If the database is down it still
  answers, with ``axiom_dependency_up{dependency="database"} 0`` and the process series.
  Neither is in the API schema.
"""

from __future__ import annotations

import logging
import threading
import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from typing import Annotated, Any

from fastapi import APIRouter, Header, Request, Response
from fastapi.responses import JSONResponse
from sqlalchemy import select, text

from axiom_api import __version__, fleet, signing, telemetry
from axiom_api.errors import ApiError, log_database_unavailable
from axiom_api.observability import AUDIT_FAILURES, gauge, process_lines
from axiom_api.persistence.db import utcnow
from axiom_api.persistence.migrate import current_revision, head_revision
from axiom_api.persistence.models import Job, RunnerInstance
from axiom_api.ratelimit import RATE_LIMITED, SIGNIN_LOCKOUTS
from axiom_api.security import token_matches
from axiom_api.state import AppState, get_state

router = APIRouter(tags=["ops"], include_in_schema=False)
log = logging.getLogger("axiom.ops")
REQUIRED = ("database", "schema", "object_store", "signing_key")

# Checks run on a small pool so a hung dependency cannot hold the request past the timeout.
# At most MAX_IN_FLIGHT checks of one dependency run at once: beyond that (checks left
# hanging by earlier probes) the check is reported failed at once, so a hung database
# cannot pile up threads or starve the other checks.
MAX_IN_FLIGHT = 4
_POOL = ThreadPoolExecutor(max_workers=16, thread_name_prefix="ready")
_RUNNING: dict[str, int] = {}
_RUNNING_LOCK = threading.Lock()


@dataclass(frozen=True)
class CheckResult:
    ok: bool
    seconds: float
    required: bool = True
    detail: dict[str, Any] | None = None


def _timed(name: str, fn: Callable[[], Any], timeout: float) -> tuple[bool, float, Any]:
    with _RUNNING_LOCK:
        if _RUNNING.get(name, 0) >= MAX_IN_FLIGHT:
            log.warning("readiness check still hanging", extra={"fields": {"check": name}})
            return False, 0.0, None
        _RUNNING[name] = _RUNNING.get(name, 0) + 1

    def run() -> Any:
        try:
            return fn()
        finally:
            with _RUNNING_LOCK:
                _RUNNING[name] -= 1

    started = time.perf_counter()
    future = _POOL.submit(run)
    try:
        value = future.result(timeout=timeout)
        return True, time.perf_counter() - started, value
    except TimeoutError:
        log.warning("readiness check timed out", extra={"fields": {"check": name}})
        return False, time.perf_counter() - started, None
    except Exception as exc:  # noqa: BLE001 - reported as a failed check
        if name == "database":
            log_database_unavailable("ready", exc)
        return False, time.perf_counter() - started, None


def _database(state: AppState) -> bool:
    with state.engine.connect() as conn:
        conn.execute(text("SELECT 1"))
    return current_revision(state.engine) == head_revision()


def _runners(state: AppState) -> dict[str, Any]:
    """Pools with queued jobs but no runner up (reported; not a readiness condition)."""
    now = utcnow()
    with state.sessions() as s:
        waiting = set(s.scalars(select(Job.pool).where(Job.state == "queued").distinct()))
        live = set(
            s.scalars(
                select(RunnerInstance.pool)
                .where(
                    RunnerInstance.stopped_at.is_(None),
                    RunnerInstance.last_seen_at >= now - fleet.lost_after(state.settings),
                )
                .distinct()
            )
        )
    return {"pools_up": sorted(live), "pools_waiting_without_runner": sorted(waiting - live)}


def run_checks(state: AppState, *, runners: bool = True) -> dict[str, CheckResult]:
    timeout = state.settings.ready_timeout_s
    out: dict[str, CheckResult] = {}
    ok, secs, schema_ok = _timed("database", lambda: _database(state), timeout)
    out["database"] = CheckResult(ok, secs)
    out["schema"] = CheckResult(ok and bool(schema_ok), secs)
    remote = state.store.remote
    if remote is not None:
        check = getattr(remote, "check", None) or (lambda: None)
        ok, secs, _ = _timed("object_store", check, timeout)
        out["object_store"] = CheckResult(ok, secs)
    ok, secs, _ = _timed("signing_key", lambda: signing.load_signer(state.settings), timeout)
    out["signing_key"] = CheckResult(ok, secs)
    if runners and out["database"].ok:
        ok, secs, detail = _timed("runners", lambda: _runners(state), timeout)
        ready = ok and not (detail or {}).get("pools_waiting_without_runner")
        out["runners"] = CheckResult(ready, secs, required=False, detail=detail if ok else None)
    return out


@router.get("/live")
def live() -> JSONResponse:
    return JSONResponse(
        {"status": "alive", "version": __version__}, headers={"Cache-Control": "no-store"}
    )


@router.get("/ready")
def ready(request: Request) -> JSONResponse:
    results = run_checks(get_state(request))
    required = {k: v for k, v in results.items() if v.required}
    ok = all(v.ok for v in required.values())
    if not ok:
        log.warning(
            "not ready", extra={"fields": {"failed": [k for k, v in required.items() if not v.ok]}}
        )
    dependencies = {
        name: {
            "ok": r.ok,
            "required": r.required,
            "latency_ms": round(r.seconds * 1000, 1),
            **({"detail": r.detail} if r.detail else {}),
        }
        for name, r in results.items()
    }
    return JSONResponse(
        {
            "status": "ready" if ok else "not_ready",
            "version": __version__,
            "checks": {k: v.ok for k, v in required.items()},
            "dependencies": dependencies,
        },
        status_code=200 if ok else 503,
        headers={"Cache-Control": "no-store"},
    )


def _database_lines(state: AppState) -> tuple[list[str], bool]:
    """Series read from the metadata database; empty (and False) if it cannot be read."""
    try:
        with state.sessions() as s:
            lines = fleet.job_lines(s)
            lines += fleet.runner_lines(s, state.settings)
            lines += fleet.ops_lines(s)
            if state.settings.server_mode:
                lines += fleet.session_lines(s)
        return lines, True
    except Exception as exc:  # noqa: BLE001 - the scrape still answers
        log_database_unavailable("metrics", exc)
        return [], False


@router.get("/metrics")
def metrics(request: Request, authorization: Annotated[str | None, Header()] = None) -> Response:
    state = get_state(request)
    expected = state.settings.metrics_token
    presented = (authorization or "").removeprefix("Bearer ").strip() or None
    if not expected or not token_matches(presented, expected):
        raise ApiError(404, "not_found", "Not found.")
    settings = state.settings
    checks = run_checks(state, runners=False)
    try:
        revision = current_revision(state.engine) if checks["database"].ok else None
    except Exception:  # noqa: BLE001
        revision = None
    info: dict[str, Any] = {
        "version": __version__,
        "schema_revision": revision or "unknown",
        "mode": "server" if settings.server_mode else "local",
        "metadata": "postgresql" if settings.database_url else "sqlite",
        "object_store": "s3" if settings.object_store else "local",
    }
    lines = gauge("axiom_info", "Axiom version and configuration.", [(info, 1.0)])
    lines += gauge(
        "axiom_dependency_up",
        "1 if the dependency answered this scrape's check within AXIOM_READY_TIMEOUT_S.",
        (({"dependency": k}, 1.0 if v.ok else 0.0) for k, v in checks.items()),
    )
    lines += gauge(
        "axiom_dependency_check_duration_seconds",
        "Time this scrape's dependency check took.",
        (({"dependency": k}, round(v.seconds, 6)) for k, v in checks.items()),
    )
    lines += process_lines()
    lines += state.http_metrics.render()
    lines += telemetry.AUTH_FAILURES.render()
    lines += AUDIT_FAILURES.render()
    lines += RATE_LIMITED.render() + SIGNIN_LOCKOUTS.render()
    lines += telemetry.pool_lines(state.engine)
    lines += telemetry.DB_QUERY_SECONDS.render()
    lines += telemetry.DB_ERRORS.render() + telemetry.DB_SLOW_QUERIES.render()
    lines += telemetry.OBJECT_STORE_REQUESTS.render()
    lines += telemetry.OBJECT_STORE_SECONDS.render()
    lines += telemetry.OBJECT_STORE_ERRORS.render()
    db_lines, db_ok = _database_lines(state) if checks["database"].ok else ([], False)
    lines += gauge(
        "axiom_metrics_database_ok",
        "1 if this scrape read the job, runner, session and maintenance series.",
        [({}, 1.0 if db_ok else 0.0)],
    )
    lines += db_lines
    return Response(
        "\n".join(lines) + "\n",
        media_type="text/plain; version=0.0.4; charset=utf-8",
        headers={"Cache-Control": "no-store"},
    )
