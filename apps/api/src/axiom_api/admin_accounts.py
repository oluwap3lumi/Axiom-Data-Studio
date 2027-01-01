"""``axiom-admin`` commands for accounts, administrators and sessions (ADR-022).

These are the controlled process for decisions that sign-in must not make by itself:

* ``users``: list accounts (id, e-mail, verified, disabled, administrator, live sessions).
* ``user-disable ID`` / ``user-enable ID``: a disabled account cannot sign in. Disabling also
  ends all of its sessions at once.
* ``sessions-revoke ID``: sign an account out everywhere (e.g. after a lost device).
* ``admins`` / ``admin-grant ID`` / ``admin-revoke ID``: administrator grants. A grant needs
  the account's verified e-mail on AXIOM_ADMIN_EMAILS and no other account holding a grant
  for that address. With AXIOM_ADMIN_PROVISIONING=cli this is the only way to grant.
* ``project-owner PROJECT USER``: give a project with no owner (for example one created in
  local mode before switching to server mode) its first owner.

Every change is written to the audit log as an operator action (no user id).
"""

from __future__ import annotations

import json
import sys
from collections.abc import Callable
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.orm import Session, sessionmaker

from axiom_api.auth import identity
from axiom_api.auth.audit import cli_event, record
from axiom_api.persistence import models as m
from axiom_api.persistence.db import engine_for, make_session_factory, session_scope, utcnow
from axiom_api.settings import Settings

COMMANDS = (
    "users",
    "user-disable",
    "user-enable",
    "sessions-revoke",
    "admins",
    "admin-grant",
    "admin-revoke",
    "project-owner",
)


class CommandError(Exception):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code, self.message = code, message


def _user(s: Session, user_id: str) -> m.User:
    user = s.get(m.User, user_id)
    if user is None:
        raise CommandError("user_not_found", f"no account with id {user_id}")
    return user


def _users(s: Session, settings: Settings) -> list[dict[str, Any]]:
    live = dict(
        s.execute(
            select(m.UserSession.user_id, func.count())
            .where(m.UserSession.revoked_at.is_(None), m.UserSession.expires_at > utcnow())
            .group_by(m.UserSession.user_id)
        ).all()
    )
    out = []
    for u in s.scalars(select(m.User).order_by(m.User.created_at, m.User.id)):
        out.append(
            {
                "id": u.id,
                "email": u.email,
                "email_verified": u.email_verified,
                "name": u.name,
                "disabled": u.disabled_at is not None,
                "admin": identity.is_admin(settings, u, identity.active_grant(s, u.id)),
                "live_sessions": int(live.get(u.id, 0)),
                "last_login_at": u.last_login_at.isoformat() if u.last_login_at else None,
            }
        )
    return out


def _admins(s: Session, settings: Settings) -> list[dict[str, Any]]:
    out = []
    for g in s.scalars(select(m.AdminGrant).order_by(m.AdminGrant.granted_at)):
        user = s.get(m.User, g.user_id)
        out.append(
            {
                "user_id": g.user_id,
                "email": g.email,
                "granted_by": g.granted_by,
                "granted_at": g.granted_at.isoformat(),
                "revoked": g.revoked_at is not None,
                # A grant counts only while the address is verified and still listed.
                "effective": bool(user and identity.is_admin(settings, user, g)),
            }
        )
    return out


def run(settings: Settings, cmd: str, args: Any) -> int:
    if not settings.database_url and not settings.database_path.is_file():
        print(f"error: no_workspace: no metadata database in {settings.home}", file=sys.stderr)
        return 2
    engine = engine_for(settings, "admin")
    factory = make_session_factory(engine)
    try:
        result = _dispatch(factory, settings, cmd, args)
    except CommandError as exc:
        if cmd not in ("users", "admins"):  # a refused change is evidence too (ADR-029)
            target = {"reason": exc.code, "user": str(getattr(args, "user_id", ""))}
            _audit(factory, cmd, target, "denied")
        print(f"error: {exc.code}: {exc.message}", file=sys.stderr)
        return 2
    finally:
        engine.dispose()
    print(json.dumps(result, indent=2))
    return 0


def _audit(
    factory: sessionmaker[Session], action: str, target: dict[str, str], outcome: str = "ok"
) -> None:
    record(factory, cli_event(action, outcome, target))


def _dispatch(factory: sessionmaker[Session], settings: Settings, cmd: str, args: Any) -> Any:
    reads: dict[str, Callable[[Session, Settings], Any]] = {"users": _users, "admins": _admins}
    if cmd in reads:
        with session_scope(factory, write=False) as s:
            return reads[cmd](s, settings)
    target: dict[str, str] = {}
    with session_scope(factory) as s:
        if cmd == "project-owner":
            result = _project_owner(s, args.project_id, args.user_id)
            target = {"project": args.project_id, "user": args.user_id}
        else:
            user = _user(s, args.user_id)
            target = {"user": user.id}
            if cmd == "user-disable":
                if user.disabled_at is None:
                    user.disabled_at = utcnow()
                ended = identity.revoke_sessions(s, user.id)
                result = {"user_id": user.id, "disabled": True, "sessions_ended": ended}
                target["sessions"] = str(ended)
            elif cmd == "user-enable":
                user.disabled_at = None
                result = {"user_id": user.id, "disabled": False}
            elif cmd == "sessions-revoke":
                ended = identity.revoke_sessions(s, user.id)
                result = {"user_id": user.id, "sessions_ended": ended}
                target["sessions"] = str(ended)
            elif cmd == "admin-grant":
                decision = identity.grant_admin(s, settings, user, by="cli")
                if decision.outcome == "not_listed":
                    raise CommandError(
                        "not_listed",
                        "the account's verified e-mail is not on AXIOM_ADMIN_EMAILS",
                    )
                if decision.outcome == "refused":
                    raise CommandError("refused", str(decision.reason))
                result = {"user_id": user.id, "admin": True, "outcome": decision.outcome}
            elif cmd == "admin-revoke":
                revoked = identity.revoke_admin(s, user.id)
                result = {"user_id": user.id, "admin": False, "was_admin": revoked}
            else:  # pragma: no cover - argparse limits the choices
                raise CommandError("unknown_command", cmd)
    _audit(factory, cmd, target)
    return result


def _project_owner(s: Session, project_id: str, user_id: str) -> dict[str, Any]:
    project = s.get(m.Project, project_id)
    if project is None:
        raise CommandError("project_not_found", f"no project with id {project_id}")
    user = _user(s, user_id)
    if user.disabled_at is not None or not user.email_verified:
        raise CommandError("user_not_eligible", "the account is disabled or not verified")
    owners = s.scalar(
        select(func.count())
        .select_from(m.ProjectMember)
        .where(m.ProjectMember.project_id == project_id, m.ProjectMember.role == "owner")
    )
    if owners:
        raise CommandError(
            "project_has_owner",
            "the project already has an owner, who manages its members in the app",
        )
    member = s.get(m.ProjectMember, (project_id, user_id))
    if member is None:
        s.add(m.ProjectMember(project_id=project_id, user_id=user_id, role="owner"))
    else:
        member.role, member.updated_at = "owner", utcnow()
    return {"project_id": project_id, "user_id": user_id, "role": "owner"}
