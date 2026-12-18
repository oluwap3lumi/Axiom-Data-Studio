"""Schedules (P7.2). Schedules fire only while the Axiom runner is running (local scheduler,
no background service); every decision about every scheduled time is recorded."""

from __future__ import annotations

import datetime as dt
from typing import Annotated, Literal
from zoneinfo import available_timezones

from fastapi import APIRouter, Depends, Path
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select
from sqlalchemy.orm import Session

from axiom_api.errors import not_found
from axiom_api.persistence.db import new_id
from axiom_api.persistence.models import (
    Report,
    Schedule,
    ScheduleOccurrence,
    Workflow,
    WorkflowRevision,
)
from axiom_api.routes.deps import UUID_PATTERN
from axiom_api.scheduling import Trigger, next_occurrence, occurrences, zone
from axiom_api.services.catalog import get_project
from axiom_api.state import get_session
from axiom_engine.errors import EngineError

router = APIRouter(tags=["schedules"])
SessionDep = Annotated[Session, Depends(get_session)]
Id = Annotated[str, Path(pattern=UUID_PATTERN)]
RUNNER_NOTE = "Schedules run only while the Axiom runner is running (for example `corepack pnpm dev`). Times missed while it was stopped are recorded and handled by the missed-run policy."


class ScheduleIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str = Field(min_length=1, max_length=120)
    target_kind: Literal["workflow_revision", "report"]
    target_id: str = Field(pattern=r"^[0-9a-f-]{36}$")
    trigger: Trigger
    timezone: str = Field(min_length=1, max_length=64, description="IANA name, e.g. Europe/London")
    missed_policy: Literal["skip", "run_latest"] = "skip"
    enabled: bool = True


class OccurrenceOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    occurrence_key: str
    scheduled_for: dt.datetime
    status: str
    job_id: str | None
    note: str
    created_at: dt.datetime


class ScheduleOut(BaseModel):
    id: str
    project_id: str
    name: str
    target_kind: str
    target_id: str
    target_label: str
    trigger: Trigger
    timezone: str
    missed_policy: str
    enabled: bool
    next_run_at: dt.datetime | None
    next_run_local: str | None
    last_tick_at: dt.datetime | None
    occurrences: list[OccurrenceOut]
    note: str = RUNNER_NOTE


class PreviewIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    trigger: Trigger
    timezone: str = Field(min_length=1, max_length=64)
    count: int = Field(5, ge=1, le=20)


class PreviewItem(BaseModel):
    local: str
    utc: dt.datetime
    note: str


def _target_label(session: Session, kind: str, target_id: str, project_id: str) -> str:
    if kind == "workflow_revision":
        rev = session.get(WorkflowRevision, target_id)
        wf = session.get(Workflow, rev.workflow_id) if rev else None
        if rev is None or wf is None or wf.project_id != project_id:
            raise EngineError(
                "target_missing", "The workflow revision does not exist in this project."
            )
        return f"{wf.name} (revision {rev.version_number})"
    rep = session.get(Report, target_id)
    if rep is None or rep.project_id != project_id:
        raise EngineError("target_missing", "The report does not exist in this project.")
    return f"report: {rep.title}"


def _check_zone(name: str) -> None:
    try:
        zone(name)
    except ValueError as exc:
        raise EngineError(
            "invalid_timezone",
            f"Unknown time zone {name!r}; use an IANA name such as Europe/London.",
        ) from exc


def _out(session: Session, s: Schedule) -> ScheduleOut:
    occ = session.scalars(
        select(ScheduleOccurrence)
        .where(ScheduleOccurrence.schedule_id == s.id)
        .order_by(ScheduleOccurrence.scheduled_for.desc())
        .limit(50)
    ).all()
    nxt = (
        s.next_run_at.replace(tzinfo=dt.UTC)
        if s.next_run_at and s.next_run_at.tzinfo is None
        else s.next_run_at
    )
    try:
        label = _target_label(session, s.target_kind, s.target_id, s.project_id)
    except EngineError:
        label = "(target no longer exists)"
    return ScheduleOut(
        id=s.id,
        project_id=s.project_id,
        name=s.name,
        target_kind=s.target_kind,
        target_id=s.target_id,
        target_label=label,
        trigger=Trigger.model_validate(s.trigger),
        timezone=s.timezone,
        missed_policy=s.missed_policy,
        enabled=s.enabled,
        next_run_at=nxt,
        next_run_local=nxt.astimezone(zone(s.timezone)).strftime("%Y-%m-%d %H:%M %Z")
        if nxt
        else None,
        last_tick_at=s.last_tick_at,
        occurrences=[OccurrenceOut.model_validate(o) for o in occ],
    )


@router.get("/timezones", response_model=list[str])
def timezones() -> list[str]:
    return sorted(z for z in available_timezones() if "/" in z or z == "UTC")


@router.post("/schedule-previews", response_model=list[PreviewItem])
def preview(body: PreviewIn) -> list[PreviewItem]:
    _check_zone(body.timezone)
    now = dt.datetime.now(dt.UTC)
    items = occurrences(body.trigger, body.timezone, now, now + dt.timedelta(days=400))[
        : body.count
    ]
    tz = zone(body.timezone)
    return [
        PreviewItem(
            local=o.at.astimezone(tz).strftime("%a %Y-%m-%d %H:%M %Z"), utc=o.at, note=o.note
        )
        for o in items
    ]


@router.post("/projects/{project_id}/schedules", response_model=ScheduleOut, status_code=201)
def create_schedule(project_id: Id, body: ScheduleIn, session: SessionDep) -> ScheduleOut:
    get_project(session, project_id)
    _check_zone(body.timezone)
    _target_label(session, body.target_kind, body.target_id, project_id)
    now = dt.datetime.now(dt.UTC)
    s = Schedule(
        id=new_id(),
        project_id=project_id,
        name=body.name,
        target_kind=body.target_kind,
        target_id=body.target_id,
        trigger=body.trigger.model_dump(mode="json"),
        timezone=body.timezone,
        missed_policy=body.missed_policy,
        enabled=body.enabled,
        checked_until=now,
        next_run_at=next_occurrence(body.trigger, body.timezone, now).at,
    )
    session.add(s)
    session.commit()
    return _out(session, s)


@router.get("/projects/{project_id}/schedules", response_model=list[ScheduleOut])
def list_schedules(project_id: Id, session: SessionDep) -> list[ScheduleOut]:
    get_project(session, project_id)
    return [
        _out(session, s)
        for s in session.scalars(
            select(Schedule).where(Schedule.project_id == project_id).order_by(Schedule.created_at)
        ).all()
    ]


class EnabledIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    enabled: bool


@router.post("/schedules/{schedule_id}/enabled", response_model=ScheduleOut)
def set_enabled(schedule_id: Id, body: EnabledIn, session: SessionDep) -> ScheduleOut:
    """Pausing keeps history. Resuming starts from now: times passed while paused are not run."""
    s = session.get(Schedule, schedule_id)
    if s is None:
        raise not_found("schedule")
    if body.enabled and not s.enabled:
        now = dt.datetime.now(dt.UTC)
        s.checked_until = now
        s.next_run_at = next_occurrence(Trigger.model_validate(s.trigger), s.timezone, now).at
    s.enabled = body.enabled
    session.commit()
    return _out(session, s)
