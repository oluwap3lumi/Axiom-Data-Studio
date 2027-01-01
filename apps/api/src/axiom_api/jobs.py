"""Durable job queue (SQLite or PostgreSQL): lifecycle states, transitions, claim/lease/heartbeat.

Lifecycle (separate from any analytical *semantic* status)::

    queued  -> running | cancelled
    running -> succeeded | failed | cancelled | interrupted

Terminal states never change. A running job is only marked ``cancelled`` after the
runner confirms the work stopped; until then ``cancel_requested`` is true. Jobs whose
lease expired (runner crash/restart) become ``interrupted``; retry creates a new
job + run linked through ``retry_of``.
"""

from __future__ import annotations

import datetime as dt
import hashlib
from enum import StrEnum
from typing import Any

from sqlalchemy import and_, func, select, text, update
from sqlalchemy.orm import Session

from axiom_api import observability
from axiom_api.persistence.db import new_id, utcnow
from axiom_api.persistence.models import Job, NodeRun, Project, Run


class JobState(StrEnum):
    QUEUED = "queued"
    RUNNING = "running"
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    CANCELLED = "cancelled"
    INTERRUPTED = "interrupted"


TERMINAL_STATES = frozenset(
    {JobState.SUCCEEDED, JobState.FAILED, JobState.CANCELLED, JobState.INTERRUPTED}
)
RETRYABLE_STATES = frozenset({JobState.FAILED, JobState.CANCELLED, JobState.INTERRUPTED})

ALLOWED_TRANSITIONS: dict[JobState, frozenset[JobState]] = {
    JobState.QUEUED: frozenset({JobState.RUNNING, JobState.CANCELLED}),
    JobState.RUNNING: frozenset(
        {JobState.SUCCEEDED, JobState.FAILED, JobState.CANCELLED, JobState.INTERRUPTED}
    ),
    **{s: frozenset() for s in TERMINAL_STATES},
}


class InvalidTransitionError(Exception):
    def __init__(self, current: JobState, target: JobState) -> None:
        super().__init__(f"cannot transition job from {current} to {target}")
        self.current = current
        self.target = target


# The highest queue number over *all* projects. Project-scoped job sessions let exactly this
# statement through unfiltered (it reveals one integer), so a job that queues a follow-up
# job (import -> profile) does not reuse another project's number.
NEXT_QUEUE_SEQ = select(func.max(Job.queue_seq))


def check_transition(current: JobState, target: JobState) -> None:
    if target not in ALLOWED_TRANSITIONS[current]:
        raise InvalidTransitionError(current, target)


def enqueue(
    session: Session,
    *,
    project_id: str,
    kind: str,
    payload: dict[str, Any],
    parameters: dict[str, Any] | None = None,
    input_manifest: dict[str, Any] | None = None,
    retry_of_job: Job | None = None,
) -> Job:
    """Create a run and its queued job in the caller's transaction."""
    run = Run(
        id=new_id(),
        project_id=project_id,
        kind=kind,
        status=JobState.QUEUED,
        parameters=parameters or {},
        input_manifest=input_manifest or {},
        environment={},
        retry_of=retry_of_job.run_id if retry_of_job else None,
    )
    job = Job(
        id=new_id(),
        run_id=run.id,
        project_id=project_id,
        kind=kind,
        state=JobState.QUEUED,
        attempt=(retry_of_job.attempt + 1) if retry_of_job else 1,
        payload=payload,
        cancel_requested=False,
        retry_of=retry_of_job.id if retry_of_job else None,
        # Enqueue order. Write transactions are serialised on both SQLite and PostgreSQL,
        # so max + 1 cannot be handed out twice (and the column is unique besides).
        queue_seq=(session.scalar(NEXT_QUEUE_SEQ) or 0) + 1,
        # Only runners of the project's pool take the job (P8.3).
        pool=session.scalar(select(Project.worker_pool).where(Project.id == project_id))
        or "default",
        # ADR-027: the request (or job) that queued it, so their logs join up.
        trace_id=observability.valid_trace_id(observability.trace_id.get()),
    )
    session.add(run)
    session.flush()
    session.add(job)
    session.flush()
    return job


def claim_next(
    session: Session,
    *,
    owner: str,
    lease_seconds: int,
    kinds: list[str] | None = None,
    pool: str = "default",
    per_project: int | None = None,
) -> Job | None:
    """Atomically claim the oldest queued job of ``pool``.

    A single UPDATE ... WHERE id = (subquery) AND state='queued' RETURNING statement in a
    write transaction (serialised on SQLite and PostgreSQL alike), so two concurrent claimers
    can never both win the same job.

    ``per_project`` (ADR-026): skip projects that already have that many running jobs in the
    pool, so one project cannot take every slot. On PostgreSQL the claims of a pool are
    serialised with a transaction-scoped advisory lock so the count cannot be raced; SQLite
    serialises write transactions already.
    """
    now = utcnow()
    candidate = select(Job.id).where(Job.state == JobState.QUEUED, Job.pool == pool)
    if kinds:
        candidate = candidate.where(Job.kind.in_(kinds))
    if per_project:
        bind = session.get_bind()
        if bind.dialect.name == "postgresql":
            session.execute(text("SELECT pg_advisory_xact_lock(:key)"), {"key": _pool_lock(pool)})
        busy = (
            select(Job.project_id)
            .where(Job.state == JobState.RUNNING, Job.pool == pool)
            .group_by(Job.project_id)
            .having(func.count() >= per_project)
        )
        candidate = candidate.where(Job.project_id.not_in(busy))
    # Enqueue order; timestamps can tie at coarse clock resolution.
    oldest = candidate.order_by(Job.queue_seq).limit(1).scalar_subquery()
    stmt = (
        update(Job)
        .where(and_(Job.id == oldest, Job.state == JobState.QUEUED))
        .values(
            state=JobState.RUNNING,
            lease_owner=owner,
            lease_expires_at=now + dt.timedelta(seconds=lease_seconds),
            heartbeat_at=now,
            started_at=now,
        )
        .returning(Job.id)
    )
    job_id = session.execute(stmt).scalar_one_or_none()
    if job_id is None:
        return None
    job = session.get(Job, job_id, populate_existing=True)
    if not (job is not None):
        raise RuntimeError("invariant violated: job is not None")
    session.execute(
        update(Run).where(Run.id == job.run_id).values(status=JobState.RUNNING, started_at=now)
    )
    return job


def _pool_lock(pool: str) -> int:
    """A stable signed 64-bit advisory-lock key for one pool's claims."""
    digest = hashlib.sha256(b"axiom-claim\n" + pool.encode()).digest()
    return int.from_bytes(digest[:8], "big", signed=True)


def heartbeat(session: Session, *, job_id: str, owner: str, lease_seconds: int) -> bool | None:
    """Extend the lease. Returns cancel_requested, or None if the lease was lost."""
    now = utcnow()
    result = session.execute(
        update(Job)
        .where(and_(Job.id == job_id, Job.lease_owner == owner, Job.state == JobState.RUNNING))
        .values(heartbeat_at=now, lease_expires_at=now + dt.timedelta(seconds=lease_seconds))
        .returning(Job.cancel_requested)
    ).scalar_one_or_none()
    return None if result is None else bool(result)


def finish(
    session: Session,
    *,
    job_id: str,
    owner: str,
    state: JobState,
    result: dict[str, Any] | None = None,
    error_code: str | None = None,
    error_message: str | None = None,
    error_details: dict[str, Any] | None = None,
    environment: dict[str, str] | None = None,
    environment_hash: str | None = None,
    resource_usage: dict[str, Any] | None = None,
) -> bool:
    """Move an owned running job to a terminal state. Returns False if not owned/running."""
    check_transition(JobState.RUNNING, state)
    now = utcnow()
    job_id_done = session.execute(
        update(Job)
        .where(and_(Job.id == job_id, Job.lease_owner == owner, Job.state == JobState.RUNNING))
        .values(
            state=state,
            result=result,
            error_code=error_code,
            error_message=error_message,
            error_details=error_details,
            finished_at=now,
            lease_expires_at=None,
        )
        .returning(Job.run_id)
    ).scalar_one_or_none()
    if job_id_done is None:
        return False
    values: dict[str, Any] = {
        "status": state,
        "finished_at": now,
        "error_code": error_code,
        "error_message": error_message,
    }
    if environment is not None:
        values["environment"] = environment
        values["environment_hash"] = environment_hash
    if resource_usage is not None:
        values["resource_usage"] = resource_usage
    session.execute(update(Run).where(Run.id == job_id_done).values(**values))
    return True


def request_cancel(session: Session, job: Job) -> Job:
    """Cancel a queued job immediately; flag a running job for cooperative cancellation."""
    state = JobState(job.state)
    now = utcnow()
    if state is JobState.QUEUED:
        updated = session.execute(
            update(Job)
            .where(and_(Job.id == job.id, Job.state == JobState.QUEUED))
            .values(state=JobState.CANCELLED, cancel_requested=True, finished_at=now)
            .returning(Job.id)
        ).scalar_one_or_none()
        if updated is not None:
            session.execute(
                update(Run)
                .where(Run.id == job.run_id)
                .values(status=JobState.CANCELLED, finished_at=now)
            )
        else:  # claimed concurrently: fall through to cooperative cancel
            session.execute(
                update(Job)
                .where(and_(Job.id == job.id, Job.state == JobState.RUNNING))
                .values(cancel_requested=True)
            )
    elif state is JobState.RUNNING:
        session.execute(update(Job).where(Job.id == job.id).values(cancel_requested=True))
    refreshed = session.get(Job, job.id, populate_existing=True)
    if not (refreshed is not None):
        raise RuntimeError("invariant violated: refreshed is not None")
    return refreshed


def recover_stale(session: Session, *, now: dt.datetime | None = None) -> list[str]:
    """Mark running jobs with an expired lease as interrupted. Returns their ids."""
    now = now or utcnow()
    rows = session.execute(
        update(Job)
        .where(and_(Job.state == JobState.RUNNING, Job.lease_expires_at < now))
        .values(
            state=JobState.INTERRUPTED,
            finished_at=now,
            error_code="interrupted",
            error_message="The runner stopped before this job finished.",
            lease_expires_at=None,
        )
        .returning(Job.id, Job.run_id)
    ).all()
    for _job_id, run_id in rows:
        session.execute(
            update(Run)
            .where(Run.id == run_id)
            .values(status=JobState.INTERRUPTED, finished_at=now, error_code="interrupted")
        )
        # Workflow node runs that never finished are interrupted too (committed ones stay).
        session.execute(
            update(NodeRun)
            .where(NodeRun.run_id == run_id, NodeRun.status.in_(("pending", "running")))
            .values(
                status="interrupted",
                error_code="interrupted",
                error_message="The runner stopped before this node finished.",
                finished_at=now,
            )
        )
    return [r[0] for r in rows]


def retry(session: Session, job: Job) -> Job:
    state = JobState(job.state)
    if state not in RETRYABLE_STATES:
        raise InvalidTransitionError(state, JobState.QUEUED)
    run = session.get(Run, job.run_id)
    if not (run is not None):
        raise RuntimeError("invariant violated: run is not None")
    return enqueue(
        session,
        project_id=job.project_id,
        kind=job.kind,
        payload=job.payload,
        parameters=run.parameters,
        input_manifest=run.input_manifest,
        retry_of_job=job,
    )
