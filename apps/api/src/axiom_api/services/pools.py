"""Worker pools (P8.3): which runners execute which projects' jobs.

Every project belongs to one pool ("default" unless changed). A job takes its project's pool
when it is queued, and a runner started with ``AXIOM_WORKER_POOL=<name>`` claims only jobs
of that pool. Run each pool's runner as its own OS user (or on its own host) with its own
``AXIOM_HOME`` to keep pools apart; see ADR-015.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

from sqlalchemy import func, select, update
from sqlalchemy.orm import Session

from axiom_api import jobs as jobq
from axiom_api.persistence.models import Job, Project
from axiom_api.settings import POOL_NAME
from axiom_engine.errors import EngineError


@dataclass(frozen=True)
class PoolRow:
    pool: str
    projects: int
    queued_jobs: int


@dataclass(frozen=True)
class PoolChange:
    project_id: str
    previous: str
    pool: str
    moved_jobs: int


def list_pools(session: Session) -> list[PoolRow]:
    projects: dict[str, int] = {
        pool: n
        for pool, n in session.execute(
            select(Project.worker_pool, func.count()).group_by(Project.worker_pool)
        )
    }
    queued: dict[str, int] = {
        pool: n
        for pool, n in session.execute(
            select(Job.pool, func.count())
            .where(Job.state == jobq.JobState.QUEUED)
            .group_by(Job.pool)
        )
    }
    return [
        PoolRow(pool, projects.get(pool, 0), queued.get(pool, 0))
        for pool in sorted(set(projects) | set(queued))
    ]


def set_project_pool(session: Session, project_id: str, pool: str) -> PoolChange:
    """Move a project, and its jobs still waiting in the queue, to ``pool``. Running jobs
    finish where they are."""
    if not re.fullmatch(POOL_NAME, pool):
        raise EngineError("invalid_pool", "A pool name is 1-64 of a-z, 0-9, '_' or '-'.")
    project = session.get(Project, project_id)
    if project is None:
        raise EngineError("project_not_found", "No project has this id.")
    previous = project.worker_pool
    project.worker_pool = pool
    moved = session.scalars(
        update(Job)
        .where(Job.project_id == project_id, Job.state == jobq.JobState.QUEUED)
        .values(pool=pool)
        .returning(Job.id)
    ).all()
    return PoolChange(project_id, previous, pool, len(moved))
