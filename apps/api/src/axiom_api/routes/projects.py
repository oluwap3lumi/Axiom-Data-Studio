"""Project catalog: create, list, get. In server mode, users see only their projects."""

from __future__ import annotations

import hashlib
from typing import Annotated

from fastapi import APIRouter, Depends, Path
from sqlalchemy import func, literal, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from axiom_api.errors import ApiError
from axiom_api.persistence.db import new_id
from axiom_api.persistence.models import Project, ProjectMember
from axiom_api.routes.deps import UUID_PATTERN, AccessDep, PageParams
from axiom_api.schemas import Page, ProjectCreate, ProjectOut
from axiom_api.services.catalog import get_project, name_key
from axiom_api.state import AppState, get_session, get_state

router = APIRouter(tags=["projects"])
SessionDep = Annotated[Session, Depends(get_session)]
StateDep = Annotated[AppState, Depends(get_state)]
ProjectId = Annotated[str, Path(pattern=UUID_PATTERN)]


def _out(project: Project, role: str) -> ProjectOut:
    return ProjectOut.model_validate(project).model_copy(update={"role": role})


@router.post("/projects", response_model=ProjectOut, status_code=201)
def create_project(
    body: ProjectCreate, session: SessionDep, state: StateDep, access: AccessDep
) -> ProjectOut:
    user = access.principal
    if not user.local and state.settings.project_creators == "admins" and not user.is_admin:
        raise ApiError(403, "forbidden", "Only administrators can create projects.")
    key = name_key(body.name)
    if user.user_id is not None:
        # Server mode: names are unique per creator, so a name conflict never reveals another
        # person's project. The key stays within the column's 120 characters.
        key = f"{user.user_id}:{hashlib.sha256(key.encode()).hexdigest()}"
    project = Project(id=new_id(), name=body.name, name_key=key, description=body.description)
    session.add(project)
    if user.user_id is not None:
        session.add(ProjectMember(project_id=project.id, user_id=user.user_id, role="owner"))
    try:
        session.commit()
    except IntegrityError as exc:
        raise ApiError(
            409, "project_name_conflict", "A project with this name already exists."
        ) from exc
    return _out(project, "owner")


@router.get("/projects", response_model=Page[ProjectOut])
def list_projects(session: SessionDep, page: PageParams, access: AccessDep) -> Page[ProjectOut]:
    user = access.principal
    base = select(Project, ProjectMember.role).where(Project.archived_at.is_(None))
    if user.local:
        base = select(Project, literal("owner")).where(Project.archived_at.is_(None))
    else:
        base = base.join(
            ProjectMember,
            (ProjectMember.project_id == Project.id) & (ProjectMember.user_id == user.user_id),
        )
    total = session.scalar(select(func.count()).select_from(base.subquery())) or 0
    rows = session.execute(
        base.order_by(Project.created_at.desc(), Project.id).limit(page.limit).offset(page.offset)
    ).all()
    return Page[ProjectOut](
        items=[_out(p, "owner" if user.local else str(role)) for p, role in rows],
        total=total,
        limit=page.limit,
        offset=page.offset,
    )


@router.get("/projects/{project_id}", response_model=ProjectOut)
def read_project(project_id: ProjectId, session: SessionDep, access: AccessDep) -> ProjectOut:
    return _out(get_project(session, project_id), access.role or "owner")
