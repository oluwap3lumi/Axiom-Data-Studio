"""Monitoring state kept in the metadata database (ADR-027).

Runners and ``axiom-admin`` are separate processes, often on other hosts, and a Prometheus
server cannot scrape a command that has already exited. They write what monitoring needs
into two small tables, and every API process exports it at ``/api/v1/metrics``:

* ``runner_instances``: each runner registers when it starts, renews its row every
  ``registry_interval`` seconds with its busy slots and counters, and marks it stopped on a
  clean exit. A row that stops being renewed without being stopped is a lost runner
  (killed, crashed or cut off from the database); it is reported as lost for an hour, then
  only its restart shows. Rows are kept for 24 hours.
* ``ops_runs``: one row per backup, backup verification and audit verification.

Series computed here are the same on every API host: alert rules aggregate them with
``max without (instance)``.
"""

from __future__ import annotations

import datetime as dt
import logging
import math
import re
from typing import Any

from sqlalchemy import delete, func, select
from sqlalchemy.orm import Session

from axiom_api.observability import gauge
from axiom_api.persistence.db import utcnow
from axiom_api.persistence.models import Job, OpsRun, RunnerInstance, UserSession
from axiom_api.settings import Settings

log = logging.getLogger("axiom.fleet")

RECENT = dt.timedelta(minutes=15)
RUNNER_RETENTION = dt.timedelta(hours=24)
LOST_WINDOW = dt.timedelta(hours=1)
TASKS = ("backup", "backup_verify", "backup_offsite", "audit_verify", "audit_checkpoint")
OUTCOMES = ("ok", "failed")
_LABEL = re.compile(r"^[a-z0-9_]{1,40}$")
QUANTILES = (0.5, 0.95, 0.99)


def registry_interval(settings: Settings) -> float:
    """How often a runner renews its registration (seconds)."""
    return float(max(5, settings.job_heartbeat_seconds * 2))


def lost_after(settings: Settings) -> dt.timedelta:
    """A running runner whose row is older than this is reported lost."""
    return dt.timedelta(seconds=3 * registry_interval(settings) + 5)


# --- runner side -----------------------------------------------------------------------------
def register_runner(
    session: Session, *, runner_id: str, pool: str, slots: int, version: str
) -> None:
    now = utcnow()
    row = session.get(RunnerInstance, runner_id)
    if row is None:
        session.add(
            RunnerInstance(
                id=runner_id,
                pool=pool,
                version=version[:32],
                slots=slots,
                busy=0,
                started_at=now,
                last_seen_at=now,
                stats={},
            )
        )
    else:
        row.last_seen_at, row.stopped_at = now, None


def renew_runner(
    session: Session,
    *,
    runner_id: str,
    pool: str,
    slots: int,
    busy: int,
    version: str,
    stats: dict[str, Any],
    started_at: dt.datetime,
) -> None:
    """Renew (or, if the row was removed meanwhile, re-create) this runner's row."""
    now = utcnow()
    row = session.get(RunnerInstance, runner_id)
    if row is None:
        row = RunnerInstance(
            id=runner_id, pool=pool, version=version[:32], started_at=started_at, stats={}
        )
        session.add(row)
    row.slots, row.busy, row.stats, row.last_seen_at, row.stopped_at = (
        slots,
        busy,
        stats,
        now,
        None,
    )


def stop_runner(session: Session, runner_id: str) -> None:
    row = session.get(RunnerInstance, runner_id)
    if row is not None:
        row.stopped_at = row.last_seen_at = utcnow()
        row.busy = 0


def prune_runners(session: Session) -> int:
    result = session.execute(
        delete(RunnerInstance).where(RunnerInstance.last_seen_at < utcnow() - RUNNER_RETENTION)
    )
    return int(getattr(result, "rowcount", 0) or 0)


# --- axiom-admin side ------------------------------------------------------------------------
def record_ops_run(
    settings: Settings,
    task: str,
    outcome: str,
    started_at: dt.datetime,
    details: dict[str, Any] | None = None,
) -> bool:
    """Record a maintenance result. Never fails the command: if the database cannot be
    written (it may be the reason the task failed), the monitoring staleness alerts fire."""
    if task not in TASKS or outcome not in OUTCOMES:
        raise ValueError("unknown maintenance task or outcome")
    from axiom_api.persistence.db import (  # noqa: PLC0415 - admin commands only
        engine_for,
        make_session_factory,
        session_scope,
    )

    if not settings.database_url and not settings.database_path.is_file():
        return False
    try:
        engine = engine_for(settings, "admin")
    except Exception:  # noqa: BLE001 - reported below, the task's own result stands
        log.warning("maintenance result not recorded", extra={"fields": {"task": task}})
        return False
    try:
        with session_scope(make_session_factory(engine)) as s:
            s.add(
                OpsRun(
                    task=task,
                    outcome=outcome,
                    started_at=started_at,
                    finished_at=utcnow(),
                    details=details or {},
                )
            )
        return True
    except Exception as exc:  # noqa: BLE001
        log.warning(
            "maintenance result not recorded",
            extra={"fields": {"task": task, "error": type(exc).__name__}},
        )
        return False
    finally:
        engine.dispose()


# --- scrape side -----------------------------------------------------------------------------
def _pct(values: list[float], q: float) -> float:
    ordered = sorted(values)
    return ordered[min(len(ordered) - 1, round(q * (len(ordered) - 1)))]


def _quantiles(
    values: dict[str, list[float]],
) -> list[tuple[dict[str, str], float]]:
    samples: list[tuple[dict[str, str], float]] = []
    for pool, items in sorted(values.items()):
        if items:
            for q in QUANTILES:
                samples.append(({"pool": pool, "quantile": str(q)}, _pct(items, q)))
    return samples


def _ts(value: dt.datetime) -> float:
    return round(value.timestamp(), 3)


def job_lines(s: Session) -> list[str]:
    now = utcnow()
    since = now - RECENT
    by_state = s.execute(
        select(Job.state, Job.kind, Job.pool, func.count()).group_by(Job.state, Job.kind, Job.pool)
    ).all()
    oldest = s.execute(
        select(Job.pool, func.min(Job.created_at)).where(Job.state == "queued").group_by(Job.pool)
    ).all()
    stale = s.execute(
        select(Job.pool, func.count())
        .where(Job.state == "running", Job.lease_expires_at < now)
        .group_by(Job.pool)
    ).all()
    started = s.execute(
        select(Job.pool, Job.created_at, Job.started_at)
        .where(Job.started_at.is_not(None), Job.started_at >= since)
        .limit(20_000)
    ).all()
    finished = s.execute(
        select(Job.pool, Job.kind, Job.state, func.count())
        .where(Job.finished_at.is_not(None), Job.finished_at >= since)
        .group_by(Job.pool, Job.kind, Job.state)
    ).all()
    failures = s.execute(
        select(Job.pool, Job.kind, Job.error_code, func.count())
        .where(Job.state == "failed", Job.finished_at >= since)
        .group_by(Job.pool, Job.kind, Job.error_code)
    ).all()
    durations = s.execute(
        select(Job.pool, Job.started_at, Job.finished_at)
        .where(Job.finished_at >= since, Job.started_at.is_not(None))
        .limit(20_000)
    ).all()
    retries = s.execute(
        select(Job.pool, func.count())
        .where(Job.attempt > 1, Job.created_at >= since)
        .group_by(Job.pool)
    ).all()
    delays: dict[str, list[float]] = {}
    for pool, created, began in started:
        if began is not None:
            delays.setdefault(pool, []).append(max(0.0, (began - created).total_seconds()))
    runtimes: dict[str, list[float]] = {}
    for pool, began, ended in durations:
        if began is not None and ended is not None:
            runtimes.setdefault(pool, []).append(max(0.0, (ended - began).total_seconds()))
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
    lines += gauge(
        "axiom_job_start_delay_seconds",
        "Queue delay (created to started) of jobs started in the last 15 minutes, by pool.",
        _quantiles(delays),
    )
    lines += gauge(
        "axiom_jobs_finished_last_15m",
        "Jobs that finished in the last 15 minutes, by pool, kind and final state.",
        (({"pool": p, "kind": k, "state": st}, float(n)) for p, k, st, n in finished),
    )
    lines += gauge(
        "axiom_job_failures_last_15m",
        "Jobs that failed in the last 15 minutes, by pool, kind and error code.",
        (
            ({"pool": p, "kind": k, "error_code": (c or "none")[:64]}, float(n))
            for p, k, c, n in failures
        ),
    )
    lines += gauge(
        "axiom_job_duration_seconds",
        "Run time (started to finished) of jobs that finished in the last 15 minutes, by pool.",
        _quantiles(runtimes),
    )
    lines += gauge(
        "axiom_job_retries_last_15m",
        "Retried jobs (attempt 2 or later) queued in the last 15 minutes, by pool.",
        (({"pool": p}, float(n)) for p, n in retries),
    )
    return lines


def _clean_counts(value: Any) -> dict[str, float]:
    """A runner's counters, checked: the row is written with the worker role, so it is
    treated as untrusted. Only short lower-case keys and finite non-negative numbers."""
    if not isinstance(value, dict):
        return {}
    out: dict[str, float] = {}
    for k, v in list(value.items())[:50]:
        number = _number(v)
        if isinstance(k, str) and _LABEL.match(k) and number is not None:
            out[k] = number
    return out


def _number(value: Any) -> float | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int | float) and math.isfinite(value) and value >= 0:
        return float(value)
    return None


def runner_lines(s: Session, settings: Settings) -> list[str]:
    now = utcnow()
    limit = now - lost_after(settings)
    rows = s.scalars(
        select(RunnerInstance).where(RunnerInstance.last_seen_at >= now - RUNNER_RETENTION)
    ).all()
    up: dict[str, int] = {}
    lost: dict[str, int] = {}
    slots: dict[str, int] = {}
    busy: dict[str, int] = {}
    starts: dict[str, int] = {}
    per: list[tuple[RunnerInstance, dict[str, Any]]] = []
    for r in rows:
        if r.started_at >= now - dt.timedelta(hours=1):
            starts[r.pool] = starts.get(r.pool, 0) + 1
        if r.stopped_at is not None:
            continue
        if r.last_seen_at < limit:
            if r.last_seen_at >= now - LOST_WINDOW:
                lost[r.pool] = lost.get(r.pool, 0) + 1
            continue
        up[r.pool] = up.get(r.pool, 0) + 1
        slots[r.pool] = slots.get(r.pool, 0) + max(0, r.slots)
        busy[r.pool] = busy.get(r.pool, 0) + max(0, min(r.busy, r.slots))
        per.append((r, r.stats if isinstance(r.stats, dict) else {}))
    pools = sorted({*up, *lost, *starts})
    lines = gauge(
        "axiom_runners",
        "Registered runners by pool and status: up (renewing) or lost (stopped renewing "
        "without a clean stop, within the last hour).",
        [({"pool": p, "status": "up"}, float(up.get(p, 0))) for p in pools]
        + [({"pool": p, "status": "lost"}, float(lost.get(p, 0))) for p in pools],
    )
    lines += gauge(
        "axiom_runner_slots",
        "Job slots of the runners that are up, by pool.",
        (({"pool": p}, float(slots.get(p, 0))) for p in pools),
    )
    lines += gauge(
        "axiom_runner_slots_busy",
        "Job slots running a job, by pool.",
        (({"pool": p}, float(busy.get(p, 0))) for p in pools),
    )
    lines += gauge(
        "axiom_runner_starts_last_hour",
        "Runner processes started in the last hour, by pool (restarts show here).",
        (({"pool": p}, float(starts.get(p, 0))) for p in pools),
    )
    start_times, ages, cpu, rss, jobs, s3_errors, db_errors = [], [], [], [], [], [], []
    for r, stats in per:
        base = {"pool": r.pool, "runner": r.id}
        start_times.append((base, _ts(r.started_at)))
        ages.append((base, max(0.0, (now - r.last_seen_at).total_seconds())))
        if (v := _number(stats.get("cpu_seconds"))) is not None:
            cpu.append((base, v))
        if (v := _number(stats.get("resident_bytes"))) is not None:
            rss.append((base, v))
        for state, n in _clean_counts(stats.get("jobs")).items():
            jobs.append(({**base, "state": state}, n))
        for op, n in _clean_counts(stats.get("object_store_errors")).items():
            s3_errors.append(({**base, "operation": op}, n))
        for kind, n in _clean_counts(stats.get("db_errors")).items():
            db_errors.append(({**base, "kind": kind}, n))
    lines += gauge(
        "axiom_runner_start_time_seconds", "Start time of each runner (Unix seconds).", start_times
    )
    lines += gauge(
        "axiom_runner_heartbeat_age_seconds",
        "Seconds since each runner last renewed its registration.",
        ages,
    )
    lines += _counter(
        "axiom_runner_cpu_seconds_total", "CPU time of each runner process (not its jobs).", cpu
    )
    lines += gauge(
        "axiom_runner_resident_memory_bytes",
        "Resident memory of each runner process (Linux; not its jobs).",
        rss,
    )
    lines += _counter("axiom_runner_jobs_total", "Jobs each runner finished, by final state.", jobs)
    lines += _counter(
        "axiom_runner_object_store_errors_total",
        "Object-store operations that failed in each runner process, by operation.",
        s3_errors,
    )
    lines += _counter(
        "axiom_runner_db_errors_total",
        "Metadata database errors in each runner process, by kind.",
        db_errors,
    )
    return lines


def _counter(name: str, help_text: str, samples: list[tuple[dict[str, str], float]]) -> list[str]:
    lines = gauge(name, help_text, samples)
    lines[1] = f"# TYPE {name} counter"
    return lines


def session_lines(s: Session) -> list[str]:
    """Server mode: signed-in sessions and recently active users (counts only)."""
    now = utcnow()
    active = s.scalar(
        select(func.count())
        .select_from(UserSession)
        .where(UserSession.revoked_at.is_(None), UserSession.expires_at > now)
    )
    samples = []
    for window, delta in (("15m", RECENT), ("24h", dt.timedelta(hours=24))):
        n = s.scalar(
            select(func.count(func.distinct(UserSession.user_id))).where(
                UserSession.last_seen_at >= now - delta
            )
        )
        samples.append(({"window": window}, float(n or 0)))
    lines = gauge(
        "axiom_user_sessions_active",
        "Signed-in sessions that are neither expired nor revoked.",
        [({}, float(active or 0))],
    )
    lines += gauge(
        "axiom_users_active",
        "Users with a session seen in the window (15m or 24h).",
        samples,
    )
    return lines


def ops_lines(s: Session) -> list[str]:
    last = s.execute(
        select(OpsRun.task, OpsRun.outcome, func.max(OpsRun.finished_at)).group_by(
            OpsRun.task, OpsRun.outcome
        )
    ).all()
    lines = gauge(
        "axiom_ops_last_run_timestamp_seconds",
        "When each maintenance task (backup, backup_verify, audit_verify) last finished, by "
        "outcome (Unix seconds).",
        (({"task": t, "outcome": o}, _ts(at)) for t, o, at in last if t in TASKS and at),
    )
    latest: list[tuple[dict[str, str], float]] = []
    size: list[tuple[dict[str, str], float]] = []
    for task in TASKS:
        row = s.scalars(
            select(OpsRun).where(OpsRun.task == task).order_by(OpsRun.finished_at.desc()).limit(1)
        ).first()
        if row is None:
            continue
        latest.append(({"task": task}, 1.0 if row.outcome == "ok" else 0.0))
        v = _number((row.details or {}).get("bytes"))
        if task == "backup" and row.outcome == "ok" and v is not None:
            size.append(({}, v))
    lines += gauge(
        "axiom_ops_last_run_success",
        "1 if the latest run of each maintenance task succeeded, else 0.",
        latest,
    )
    lines += gauge(
        "axiom_backup_last_size_bytes", "Size of the latest backup, if it succeeded.", size
    )
    return lines
