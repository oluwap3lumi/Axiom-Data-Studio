"""Job lifecycle (status, cancel, retry) and run evidence."""

from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Depends, Path, Response
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from axiom_api import jobs as jobq
from axiom_api.errors import ApiError, not_found
from axiom_api.persistence.models import Job, Run
from axiom_api.routes.deps import UUID_PATTERN, PageParams
from axiom_api.schemas import JobOut, Page, RunOut
from axiom_api.services.catalog import get_job, get_project
from axiom_api.state import get_session

router = APIRouter(tags=["jobs"])
SessionDep = Annotated[Session, Depends(get_session)]
Id = Annotated[str, Path(pattern=UUID_PATTERN)]
POLL_AFTER_SECONDS = "1"


@router.get("/jobs/{job_id}", response_model=JobOut)
def read_job(job_id: Id, session: SessionDep, response: Response) -> JobOut:
    job = get_job(session, job_id)
    if job.state in (jobq.JobState.QUEUED, jobq.JobState.RUNNING):
        response.headers["Retry-After"] = POLL_AFTER_SECONDS
    return JobOut.model_validate(job)


@router.post("/jobs/{job_id}/cancel", response_model=JobOut)
def cancel_job(job_id: Id, session: SessionDep) -> JobOut:
    job = get_job(session, job_id)
    if jobq.JobState(job.state) in jobq.TERMINAL_STATES:
        raise ApiError(409, "job_not_cancellable", f"The job is already {job.state}.")
    updated = jobq.request_cancel(session, job)
    session.commit()
    return JobOut.model_validate(updated)


@router.post("/jobs/{job_id}/retry", response_model=JobOut, status_code=202)
def retry_job(job_id: Id, session: SessionDep) -> JobOut:
    job = get_job(session, job_id)
    try:
        new_job = jobq.retry(session, job)
    except jobq.InvalidTransitionError as exc:
        raise ApiError(409, "job_not_retryable", f"A {job.state} job cannot be retried.") from exc
    session.commit()
    return JobOut.model_validate(new_job)


@router.get("/projects/{project_id}/jobs", response_model=Page[JobOut])
def list_project_jobs(project_id: Id, session: SessionDep, page: PageParams) -> Page[JobOut]:
    get_project(session, project_id)
    base = select(Job).where(Job.project_id == project_id)
    total = session.scalar(select(func.count()).select_from(base.subquery())) or 0
    rows = session.scalars(
        base.order_by(Job.created_at.desc(), Job.id).limit(page.limit).offset(page.offset)
    ).all()
    return Page[JobOut](
        items=[JobOut.model_validate(j) for j in rows],
        total=total,
        limit=page.limit,
        offset=page.offset,
    )


@router.get("/runs/{run_id}", response_model=RunOut)
def read_run(run_id: Id, session: SessionDep) -> RunOut:
    run = session.get(Run, run_id)
    if run is None:
        raise not_found("run")
    get_project(session, run.project_id)
    return RunOut.model_validate(run)
