"""Local scheduler (P7.2). Runs inside the runner process, so schedules fire only while the
runner is running; there is no background service.

``tick(now)`` handles every enabled schedule whose ``next_run_at`` has passed:

* it lists the occurrences between ``checked_until`` and ``now`` (time-zone and DST rules in
  ``scheduling.py``);
* occurrences older than ``MISSED_GRACE`` are *missed* (the runner was not running): policy
  ``skip`` records them as ``skipped_missed``; ``run_latest`` runs only the most recent missed
  one when nothing is on time;
* an on-time occurrence starts a job unless the previous job of the same schedule is still
  queued or running (``skipped_overlap``); a target that cannot start is ``failed_to_start``;
* every decision is a row keyed by ``(schedule, local wall time)`` with a unique constraint,
  inserted before any job is queued — so restarts or two concurrent tickers never start the
  same occurrence twice;
* ``checked_until`` and ``next_run_at`` are persisted.
"""

from __future__ import annotations

import datetime as dt
import logging
from dataclasses import dataclass, field
from typing import Any

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, sessionmaker

from axiom_api import jobs as jobq
from axiom_api.errors import ApiError
from axiom_api.persistence.db import new_id, session_scope
from axiom_api.persistence.models import (
    Job,
    Report,
    Schedule,
    ScheduleOccurrence,
    Workflow,
    WorkflowRevision,
)
from axiom_api.scheduling import Occurrence, Trigger, next_occurrence, occurrences
from axiom_engine.errors import EngineError

log = logging.getLogger("axiom.scheduler")
MISSED_GRACE = dt.timedelta(minutes=5)
ACTIVE = {jobq.JobState.QUEUED, jobq.JobState.RUNNING}


@dataclass
class TickResult:
    started: list[str] = field(default_factory=list)  # occurrence keys
    skipped_missed: list[str] = field(default_factory=list)
    skipped_overlap: list[str] = field(default_factory=list)
    failed: list[str] = field(default_factory=list)
    duplicates: int = 0


def start_target(session: Session, schedule: Schedule) -> Job:
    """Queue the schedule's target exactly as the API would."""
    if schedule.target_kind == "workflow_revision":
        from axiom_api.routes.workflows import enqueue_revision_run  # noqa: PLC0415 - avoid cycle

        rev = session.get(WorkflowRevision, schedule.target_id)
        wf = session.get(Workflow, rev.workflow_id) if rev else None
        if rev is None or wf is None or wf.project_id != schedule.project_id:
            raise EngineError("target_missing", "The scheduled workflow revision no longer exists.")
        return enqueue_revision_run(session, rev, wf)
    report = session.get(Report, schedule.target_id)
    if report is None or report.project_id != schedule.project_id:
        raise EngineError("target_missing", "The scheduled report no longer exists.")
    return jobq.enqueue(
        session,
        project_id=schedule.project_id,
        kind="report.render",
        payload={"report_id": report.id},
        parameters={"report_id": report.id, "schedule_id": schedule.id},
        input_manifest={
            "report_id": report.id,
            "definition_updated_at": report.updated_at.isoformat(),
        },
    )


def _record(
    session: Session, schedule: Schedule, occ: Occurrence, status: str, note: str
) -> ScheduleOccurrence | None:
    row = ScheduleOccurrence(
        id=new_id(),
        schedule_id=schedule.id,
        occurrence_key=occ.key,
        scheduled_for=occ.at,
        status=status,
        note="; ".join(x for x in (occ.note, note) if x),
    )
    try:
        with session.begin_nested():
            session.add(row)
            session.flush()
    except IntegrityError:
        return None  # already decided (restart or another ticker): never start it twice
    return row


def _overlapping(session: Session, schedule: Schedule) -> bool:
    jobs = session.scalars(
        select(Job.state)
        .join(ScheduleOccurrence, ScheduleOccurrence.job_id == Job.id)
        .where(ScheduleOccurrence.schedule_id == schedule.id)
    ).all()
    return any(state in ACTIVE for state in jobs)


def tick_schedule(
    session: Session, schedule: Schedule, now: dt.datetime, result: TickResult
) -> None:
    trigger = Trigger.model_validate(schedule.trigger)
    after = (
        schedule.checked_until.replace(tzinfo=dt.UTC)
        if schedule.checked_until.tzinfo is None
        else schedule.checked_until
    )
    due = occurrences(trigger, schedule.timezone, after, now)
    on_time = [o for o in due if now - o.at <= MISSED_GRACE]
    missed = [o for o in due if now - o.at > MISSED_GRACE]
    run_missed = missed[-1:] if schedule.missed_policy == "run_latest" and not on_time else []
    for occ in missed:
        if occ in run_missed:
            continue
        if (
            _record(
                session,
                schedule,
                occ,
                "skipped_missed",
                "the runner was not running at this time (missed-run policy: skip)",
            )
            is None
        ):
            result.duplicates += 1
        else:
            result.skipped_missed.append(occ.key)
    for occ in [*run_missed, *on_time]:
        late = " (missed; run once under policy run_latest)" if occ in run_missed else ""
        if _overlapping(session, schedule):
            if (
                _record(
                    session,
                    schedule,
                    occ,
                    "skipped_overlap",
                    "the previous run of this schedule had not finished" + late,
                )
                is None
            ):
                result.duplicates += 1
            else:
                result.skipped_overlap.append(occ.key)
            continue
        row = _record(session, schedule, occ, "started", late.strip(" ()"))
        if row is None:
            result.duplicates += 1
            continue
        try:
            with session.begin_nested():
                job = start_target(session, schedule)
            row.job_id = job.id
            result.started.append(occ.key)
        except (EngineError, ApiError) as exc:
            row.status = "failed_to_start"
            row.note = "; ".join(x for x in (row.note, getattr(exc, "message", str(exc))) if x)[
                :2000
            ]
            result.failed.append(occ.key)
    schedule.checked_until = now
    schedule.last_tick_at = now
    schedule.next_run_at = next_occurrence(trigger, schedule.timezone, now).at


def tick(sessions: sessionmaker[Session], now: dt.datetime | None = None) -> TickResult:
    now = now or dt.datetime.now(dt.UTC)
    result = TickResult()
    with session_scope(sessions) as s:
        ids = s.scalars(
            select(Schedule.id).where(Schedule.enabled.is_(True), Schedule.next_run_at <= now)
        ).all()
    for sid in ids:
        try:
            with session_scope(sessions) as s:  # BEGIN IMMEDIATE: tickers serialise per schedule
                sched = s.get(Schedule, sid)
                if sched is None or not sched.enabled:
                    continue
                tick_schedule(s, sched, now, result)
        except Exception:
            log.exception("schedule %s tick failed", sid)
    if result.started or result.skipped_missed or result.skipped_overlap or result.failed:
        log.info(
            "scheduler: started %s, missed %s, overlap %s, failed %s",
            result.started,
            result.skipped_missed,
            result.skipped_overlap,
            result.failed,
        )
    return result


def summary(schedule: Schedule) -> dict[str, Any]:
    return {
        "id": schedule.id,
        "next_run_at": schedule.next_run_at,
        "checked_until": schedule.checked_until,
    }
