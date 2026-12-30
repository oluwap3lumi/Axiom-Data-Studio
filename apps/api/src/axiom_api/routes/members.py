"""Project members and the project audit log (server mode).

Members are added by e-mail address. The person must have signed in once and the provider
must have verified the address, so that an unverified address cannot grant access. A project
always keeps at least one owner.
"""

from __future__ import annotations

import datetime as dt
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, Path
from pydantic import BaseModel, Field
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from axiom_api.errors import ApiError
from axiom_api.persistence.db import utcnow
from axiom_api.persistence.models import ProjectMember, User
from axiom_api.routes.auth import AuditEventOut, audit_page
from axiom_api.routes.deps import UUID_PATTERN, AccessDep, PageParams
from axiom_api.schemas import Page
from axiom_api.services.catalog import get_project
from axiom_api.state import AppState, get_session, get_state

router = APIRouter(tags=["members"])
SessionDep = Annotated[Session, Depends(get_session)]
StateDep = Annotated[AppState, Depends(get_state)]
Id = Annotated[str, Path(pattern=UUID_PATTERN)]
Role = Literal["viewer", "editor", "owner"]


class MemberOut(BaseModel):
    user_id: str
    email: str | None
    name: str | None
    role: Role
    created_at: dt.datetime


class MemberSet(BaseModel):
    email: str = Field(min_length=3, max_length=320)
    role: Role


class MemberRemove(BaseModel):
    user_id: str = Field(pattern=UUID_PATTERN)


def _server(state: AppState) -> None:
    if not state.settings.server_mode:
        raise ApiError(409, "local_mode", "Local mode has one user; there are no members.")


def _members(session: Session, project_id: str) -> list[MemberOut]:
    rows = session.execute(
        select(ProjectMember, User)
        .join(User, User.id == ProjectMember.user_id)
        .where(ProjectMember.project_id == project_id)
        .order_by(User.email, User.id)
    ).all()
    return [
        MemberOut(user_id=u.id, email=u.email, name=u.name, role=pm.role, created_at=pm.created_at)
        for pm, u in rows
    ]


def _owners(session: Session, project_id: str) -> int:
    return (
        session.scalar(
            select(func.count())
            .select_from(ProjectMember)
            .where(ProjectMember.project_id == project_id, ProjectMember.role == "owner")
        )
        or 0
    )


@router.get("/projects/{project_id}/members", response_model=list[MemberOut])
def list_members(project_id: Id, session: SessionDep, state: StateDep) -> list[MemberOut]:
    _server(state)
    get_project(session, project_id)
    return _members(session, project_id)


@router.post("/projects/{project_id}/members", response_model=list[MemberOut])
def set_member(
    project_id: Id, body: MemberSet, session: SessionDep, state: StateDep, access: AccessDep
) -> list[MemberOut]:
    _server(state)
    get_project(session, project_id)
    email = body.email.strip().lower()
    matches = session.scalars(
        select(User)
        .where(User.email == email, User.email_verified.is_(True), User.disabled_at.is_(None))
        .limit(2)
    ).all()
    if len(matches) > 1:
        # ADR-022: two accounts (e.g. from different subjects) share this verified address.
        # Picking one would give access to whoever happens to come first.
        raise ApiError(
            409,
            "ambiguous_user",
            "Several accounts use this e-mail address. Ask an administrator to disable the"
            " one that should not be used (axiom-admin users).",
        )
    user = matches[0] if matches else None
    if user is None:
        raise ApiError(
            404,
            "user_not_found",
            "No one has signed in with this verified e-mail address yet. Ask them to sign in once.",
        )
    member = session.get(ProjectMember, (project_id, user.id))
    if member is None:
        session.add(
            ProjectMember(
                project_id=project_id,
                user_id=user.id,
                role=body.role,
                added_by=access.principal.user_id,
            )
        )
    else:
        if member.role == "owner" and body.role != "owner" and _owners(session, project_id) <= 1:
            raise ApiError(409, "last_owner", "A project needs at least one owner.")
        member.role, member.updated_at = body.role, utcnow()
    session.commit()
    return _members(session, project_id)


@router.post("/projects/{project_id}/members/remove", response_model=list[MemberOut])
def remove_member(
    project_id: Id, body: MemberRemove, session: SessionDep, state: StateDep
) -> list[MemberOut]:
    _server(state)
    get_project(session, project_id)
    member = session.get(ProjectMember, (project_id, body.user_id))
    if member is None:
        raise ApiError(404, "member_not_found", "This person is not a member of the project.")
    if member.role == "owner" and _owners(session, project_id) <= 1:
        raise ApiError(409, "last_owner", "A project needs at least one owner.")
    session.delete(member)
    session.commit()
    return _members(session, project_id)


@router.get("/projects/{project_id}/audit", response_model=Page[AuditEventOut])
def project_audit(
    project_id: Id, session: SessionDep, state: StateDep, page: PageParams
) -> Page[AuditEventOut]:
    _server(state)
    get_project(session, project_id)
    return audit_page(session, page, project_id)
