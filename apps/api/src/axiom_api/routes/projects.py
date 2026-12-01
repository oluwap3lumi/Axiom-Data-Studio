"""Project catalog: create, list, get."""

from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Depends, Path
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from axiom_api.errors import ApiError
from axiom_api.persistence.db import new_id
from axiom_api.persistence.models import Project
from axiom_api.routes.deps import UUID_PATTERN, PageParams
from axiom_api.schemas import Page, ProjectCreate, ProjectOut
from axiom_api.services.catalog import get_project, name_key
from axiom_api.state import get_session

router = APIRouter(tags=["projects"])
SessionDep = Annotated[Session, Depends(get_session)]
ProjectId = Annotated[str, Path(pattern=UUID_PATTERN)]


@router.post("/projects", response_model=ProjectOut, status_code=201)
def create_project(body: ProjectCreate, session: SessionDep) -> ProjectOut:
    project = Project(
        id=new_id(), name=body.name, name_key=name_key(body.name), description=body.description
    )
    session.add(project)
    try:
        session.commit()
    except IntegrityError as exc:
        raise ApiError(
            409, "project_name_conflict", "A project with this name already exists."
        ) from exc
    return ProjectOut.model_validate(project)


@router.get("/projects", response_model=Page[ProjectOut])
def list_projects(session: SessionDep, page: PageParams) -> Page[ProjectOut]:
    base = select(Project).where(Project.archived_at.is_(None))
    total = session.scalar(select(func.count()).select_from(base.subquery())) or 0
    rows = session.scalars(
        base.order_by(Project.created_at.desc(), Project.id).limit(page.limit).offset(page.offset)
    ).all()
    return Page[ProjectOut](
        items=[ProjectOut.model_validate(p) for p in rows],
        total=total,
        limit=page.limit,
        offset=page.offset,
    )


@router.get("/projects/{project_id}", response_model=ProjectOut)
def read_project(project_id: ProjectId, session: SessionDep) -> ProjectOut:
    return ProjectOut.model_validate(get_project(session, project_id))
