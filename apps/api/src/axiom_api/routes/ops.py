"""Operator endpoints (P8.5): readiness and Prometheus metrics. See ADR-017.

* ``GET /ready``: 200 when the metadata database answers, its schema is at this version's
  migration head, object storage (if configured) answers and the signing key loads (it
  is created on first use when not configured); 503
  with the names of failed checks otherwise. No secrets, paths or error text.
* ``GET /metrics``: Prometheus text format, only with ``Authorization: Bearer
  <AXIOM_METRICS_TOKEN>``. Without a configured token the endpoint answers 404, the same as
  a wrong token, so its existence is not revealed. Neither is in the API schema.
"""

from __future__ import annotations

import datetime as dt
import logging
from typing import Annotated, Any

from fastapi import APIRouter, Header, Request, Response
from fastapi.responses import JSONResponse
from sqlalchemy import func, select, text

from axiom_api import __version__, signing
from axiom_api.errors import ApiError, log_database_unavailable
from axiom_api.observability import AUDIT_FAILURES, gauge
from axiom_api.persistence.db import utcnow
from axiom_api.persistence.migrate import current_revision, head_revision
from axiom_api.persistence.models import Job
from axiom_api.ratelimit import RATE_LIMITED, SIGNIN_LOCKOUTS
from axiom_api.security import token_matches
from axiom_api.state import AppState, get_state

router = APIRouter(tags=["ops"], include_in_schema=False)
log = logging.getLogger("axiom.ops")
ACTIVE = ("queued", "running")
RECENT = dt.timedelta(minutes=15)


def _checks(state: AppState) -> dict[str, bool]:
    checks: dict[str, bool] = {}
    try:
        with state.engine.connect() as conn:
            conn.execute(text("SELECT 1"))
        checks["database"] = True
        checks["schema"] = current_revision(state.engine) == head_revision()
    except Exception as exc:  # noqa: BLE001 - reported as a failed check
        log_database_unavailable("ready", exc)
        checks["database"] = checks["schema"] = False
    remote = state.store.remote
    if remote is not None:
        try:
            check = getattr(remote, "check", None)
            if check is not None:
                check()
            checks["object_store"] = True
        except Exception:  # noqa: BLE001
            checks["object_store"] = False
    try:
        signing.load_signer(state.settings)
        checks["signing_key"] = True
    except Exception:  # noqa: BLE001
        checks["signing_key"] = False
    return checks


@router.get("/ready")
def ready(request: Request) -> JSONResponse:
    checks = _checks(get_state(request))
    ok = all(checks.values())
    if not ok:
        log.warning(
            "not ready", extra={"fields": {"failed": [k for k, v in checks.items() if not v]}}
        )
    return JSONResponse(
        {"status": "ready" if ok else "not_ready", "version": __version__, "checks": checks},
        status_code=200 if ok else 503,
        headers={"Cache-Control": "no-store"},
    )


def _pct(values: list[float], q: float) -> float:
    ordered = sorted(values)
    return ordered[min(len(ordered) - 1, round(q * (len(ordered) - 1)))]


def _job_lines(state: AppState) -> list[str]:
    now = utcnow()
    with state.sessions() as s:
        by_state = s.execute(
            select(Job.state, Job.kind, Job.pool, func.count()).group_by(
                Job.state, Job.kind, Job.pool
            )
        ).all()
        oldest = s.execute(
            select(Job.pool, func.min(Job.created_at))
            .where(Job.state == "queued")
            .group_by(Job.pool)
        ).all()
        stale = s.execute(
            select(Job.pool, func.count())
            .where(Job.state == "running", Job.lease_expires_at < now)
            .group_by(Job.pool)
        ).all()
        started = s.execute(
            select(Job.pool, Job.created_at, Job.started_at)
            .where(Job.started_at.is_not(None), Job.started_at >= now - RECENT)
            .limit(20_000)
        ).all()
    delays: dict[str, list[float]] = {}
    for pool, created, began in started:
        if began is None:
            continue
        delays.setdefault(pool, []).append(max(0.0, (began - created).total_seconds()))
    lines = gauge(
        "axiom_jobs",
        "Jobs in the metadata database by state, kind and pool.",
        (({"state": st, "kind": k, "pool": p}, float(n)) for st, k, p, n in by_state),
    )
    lines += gauge(
        "axiom_job_queue_oldest_age_seconds",
        "Age of the oldest queued job, by pool (absent when nothing waits).",
        (({"pool": p}, max(0.0, (now - c).total_seconds())) for p, c in oldest if c),
    )
    lines += gauge(
        "axiom_jobs_lease_expired",
        "Running jobs whose runner lease has expired (runner stopped or stuck), by pool.",
        (({"pool": p}, float(n)) for p, n in stale),
    )
    samples: list[tuple[dict[str, str], float]] = []
    for pool, values in sorted(delays.items()):
        for q in (0.5, 0.95, 0.99):
            samples.append(({"pool": pool, "quantile": str(q)}, _pct(values, q)))
    lines += gauge(
        "axiom_job_start_delay_seconds",
        "Queue delay (created to started) of jobs started in the last 15 minutes, by pool.",
        samples,
    )
    return lines


@router.get("/metrics")
def metrics(request: Request, authorization: Annotated[str | None, Header()] = None) -> Response:
    state = get_state(request)
    expected = state.settings.metrics_token
    presented = (authorization or "").removeprefix("Bearer ").strip() or None
    if not expected or not token_matches(presented, expected):
        raise ApiError(404, "not_found", "Not found.")
    settings = state.settings
    info: dict[str, Any] = {
        "version": __version__,
        "schema_revision": current_revision(state.engine) or "none",
        "mode": "server" if settings.server_mode else "local",
        "metadata": "postgresql" if settings.database_url else "sqlite",
        "object_store": "s3" if settings.object_store else "local",
    }
    lines = gauge("axiom_info", "Axiom version and configuration.", [(info, 1.0)])
    lines += state.http_metrics.render()
    lines += AUDIT_FAILURES.render()
    lines += RATE_LIMITED.render() + SIGNIN_LOCKOUTS.render()
    lines += _job_lines(state)
    return Response(
        "\n".join(lines) + "\n",
        media_type="text/plain; version=0.0.4; charset=utf-8",
        headers={"Cache-Control": "no-store"},
    )
