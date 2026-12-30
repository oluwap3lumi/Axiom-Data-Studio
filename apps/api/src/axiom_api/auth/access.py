"""Who is asking, and may they? (server mode; local mode has one implicit user).

Every API route belongs to exactly one class in ``ROUTE_POLICY`` or names its resources in
the path. ``authorize`` runs before every route. It finds the project that each path
resource belongs to, requires all of them to be the same project, and checks the user's
role in it:

- viewer: read and download (GET)
- editor: also create, change and run (POST)
- owner: also manage members and read the project's audit log

People who are not members get 404, as if the project did not exist. A route that is in
neither table is refused with 500 (deny by default), and a test lists every route in the
OpenAPI schema to make sure none is unclassified.
"""

from __future__ import annotations

import datetime as dt
import re
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session
from starlette.requests import Request

from axiom_api.auth import identity
from axiom_api.auth.oidc import sha256_hex
from axiom_api.errors import ApiError
from axiom_api.persistence import models as m
from axiom_api.persistence.db import utcnow
from axiom_api.settings import Settings

ROLES = {"viewer": 1, "editor": 2, "owner": 3}
SESSION_TOUCH_S = 60


@dataclass(frozen=True)
class Principal:
    user_id: str | None  # None only in local mode
    email: str | None
    name: str | None
    is_admin: bool
    local: bool = False


LOCAL = Principal(user_id=None, email=None, name="Local user", is_admin=True, local=True)


def cookie_name(settings: Settings) -> str:
    # "__Host-" makes browsers refuse the cookie unless it is Secure, host-only and Path=/.
    return "__Host-axiom_session" if settings.secure_cookies else "axiom_session"


def is_admin(session: Session, settings: Settings, user: m.User) -> bool:
    """ADR-022: an active grant bound to this account and a verified, still-listed address."""
    return identity.is_admin(settings, user, identity.active_grant(session, user.id))


def _signed_out() -> ApiError:
    return ApiError(401, "not_signed_in", "Please sign in.")


def principal_for_session(session: Session, settings: Settings, token: str | None) -> Principal:
    """Look up a session cookie. Expired, idle, revoked or disabled sessions sign the user out,
    and so does an address no longer in AXIOM_OIDC_ALLOWED_DOMAINS (ADR-022)."""
    if not token or len(token) > 200:
        raise _signed_out()
    rec = session.scalar(select(m.UserSession).where(m.UserSession.token_hash == sha256_hex(token)))
    now = utcnow()
    if rec is None or rec.revoked_at is not None or rec.expires_at <= now:
        raise _signed_out()
    if now - rec.last_seen_at > dt.timedelta(minutes=settings.session_idle_minutes):
        raise _signed_out()
    user = session.get(m.User, rec.user_id)
    if user is None or user.disabled_at is not None:
        raise _signed_out()
    if not identity.email_allowed(settings, user.email, user.email_verified):
        raise _signed_out()
    if (now - rec.last_seen_at).total_seconds() > SESSION_TOUCH_S:
        rec.last_seen_at = now  # sliding idle timeout, written at most once a minute
        session.commit()
    return Principal(user.id, user.email, user.name, is_admin(session, settings, user))


# --- which project does a path resource belong to? --------------------------------------

# Resolver: (session, id) -> (project id, private owner user id or None), or None if missing.
Resolver = Callable[[Session, str], "tuple[str, str | None] | None"]


def _direct(model: Any) -> Resolver:
    def resolve(s: Session, ident: str) -> tuple[str, str | None] | None:
        row = s.get(model, ident)
        return None if row is None else (row.project_id, None)

    return resolve


def _via(model: Any, parent_attr: str, parent: Resolver) -> Resolver:
    def resolve(s: Session, ident: str) -> tuple[str, str | None] | None:
        row = s.get(model, ident)
        return None if row is None else parent(s, getattr(row, parent_attr))

    return resolve


def _conversation(s: Session, ident: str) -> tuple[str, str | None] | None:
    row = s.get(m.CopilotConversation, ident)
    return None if row is None else (row.project_id, row.user_id)


def _project(s: Session, ident: str) -> tuple[str, str | None] | None:
    row = s.get(m.Project, ident)
    return None if row is None or row.archived_at is not None else (row.id, None)


_DATASET = _direct(m.Dataset)
_WORKFLOW = _direct(m.Workflow)
_RUN = _direct(m.Run)
_REPORT = _direct(m.Report)

# Keyed by the path segment before the parameter: "/datasets/{dataset_id}" -> "datasets".
RESOLVERS: dict[str, Resolver] = {
    "projects": _project,
    "jobs": _direct(m.Job),
    "runs": _RUN,
    "uploads": _direct(m.Upload),
    "datasets": _DATASET,
    "dataset-versions": _via(m.DatasetVersion, "dataset_id", _DATASET),
    "artifacts": _direct(m.Artifact),
    "workflows": _WORKFLOW,
    "workflow-revisions": _via(m.WorkflowRevision, "workflow_id", _WORKFLOW),
    "node-runs": _via(m.NodeRun, "run_id", _RUN),
    "analysis-results": _direct(m.AnalysisResult),
    "models": _direct(m.ModelVersion),
    "documents": _direct(m.QualDocument),
    "codebooks": _direct(m.QualCodebook),
    "annotations": _direct(m.QualAnnotation),
    "decision-models": _direct(m.DecisionModel),
    "decision-runs": _direct(m.DecisionRun),
    "decision-briefs": _direct(m.DecisionBrief),
    "reports": _REPORT,
    "report-renders": _via(m.ReportRender, "report_id", _REPORT),
    "schedules": _direct(m.Schedule),
    "secrets": _direct(m.ConnectorSecret),
    "connections": _direct(m.Connection),
    "dataset-sources": _direct(m.DatasetSource),
    "conversations": _conversation,
    "actions": _via(m.CopilotAction, "conversation_id", _conversation),
}

# Path parameters that are not resources (a port name, a revision number, a method name).
NON_RESOURCE = {("outputs", "port"), ("revisions", "number"), ("stat-methods", "method_id")}

# Routes with no project in the path. "public": no sign-in (the BFF still adds the service
# token). "user": any signed-in user. "admin": deployment administrators.
ROUTE_POLICY: dict[str, str] = {
    "GET /auth/config": "public",
    "GET /auth/login": "public",
    "GET /auth/callback": "public",
    "POST /auth/logout": "public",
    "GET /me": "user",
    "GET /projects": "user",  # lists only the user's projects
    "POST /projects": "user",  # AXIOM_PROJECT_CREATORS may restrict this to admins
    "GET /node-types": "user",
    "GET /stat-methods": "user",
    "GET /stat-methods/{method_id}": "user",
    "POST /power-analysis": "user",
    "GET /mechanistic/templates": "user",
    "POST /mechanistic/simulate": "user",
    "GET /stat-advisor/goals": "user",
    "GET /ml/model-types": "user",
    "GET /ml/training-schema": "user",
    "GET /decision-templates/schema": "user",
    "POST /decision-templates/preview": "user",
    "GET /timezones": "user",
    "POST /schedule-previews": "user",
    "GET /copilot/status": "user",
    "GET /signing-key": "user",  # a public key
    "GET /admin/users": "admin",
    "GET /admin/audit": "admin",
}

# Project routes that need more than the method's default role.
OWNER_ROUTES = {
    "POST /projects/{project_id}/members",
    "POST /projects/{project_id}/members/remove",
    "GET /projects/{project_id}/audit",
    # A connection decides which host receives a secret (P8.4).
    "POST /projects/{project_id}/secrets",
    "POST /secrets/{secret_id}/rotate",
    "POST /projects/{project_id}/connections",
}

_PARAM = re.compile(r"/([\w-]+)/\{(\w+)\}")


def route_key(request: Request) -> str:
    route = request.scope.get("route")
    path = str(getattr(route, "path", "")).removeprefix("/api/v1")
    return f"{request.method} {path}"


def path_resources(template: str) -> list[tuple[str, str]]:
    """(collection, parameter) pairs that name resources, in path order."""
    return [(c, p) for c, p in _PARAM.findall(template) if (c, p) not in NON_RESOURCE]


@dataclass(frozen=True)
class Access:
    principal: Principal
    project_id: str | None
    role: str | None
    key: str


def _not_found() -> ApiError:
    return ApiError(404, "not_found", "Not found.")


def decide(
    session: Session,
    settings: Settings,
    principal: Principal | None,
    key: str,
    path_params: dict[str, Any],
) -> Access:
    """Raise ApiError if the request is not allowed; otherwise say what it may touch."""
    method, template = key.split(" ", 1)
    policy = ROUTE_POLICY.get(key)
    resources = path_resources(template)
    if policy == "public":
        return Access(principal or LOCAL, None, None, key)
    if principal is None:
        raise _signed_out()
    if policy is not None:
        if policy == "admin" and not principal.is_admin:
            raise ApiError(403, "forbidden", "Only administrators can do this.")
        return Access(principal, None, None, key)
    if not resources:
        raise ApiError(500, "route_not_classified", "This route has no access rule.")
    project_id: str | None = None
    for collection, param in resources:
        resolver = RESOLVERS.get(collection)
        if resolver is None:
            raise ApiError(500, "route_not_classified", "This route has no access rule.")
        found = resolver(session, str(path_params.get(param, "")))
        if found is None:
            raise _not_found()
        pid, private_owner = found
        if project_id is not None and pid != project_id:
            raise _not_found()  # resources from two projects in one request
        project_id = pid
        if private_owner is not None and not principal.local and private_owner != principal.user_id:
            raise _not_found()  # someone else's copilot conversation
    if principal.local:
        return Access(principal, project_id, "owner", key)
    member = session.get(m.ProjectMember, (project_id, principal.user_id))
    if member is None:
        raise _not_found()
    needed = "owner" if key in OWNER_ROUTES else ("viewer" if method == "GET" else "editor")
    if ROLES[member.role] < ROLES[needed]:
        raise ApiError(
            403, "forbidden", f"Your role in this project is {member.role}; this needs {needed}."
        )
    return Access(principal, project_id, member.role, key)
