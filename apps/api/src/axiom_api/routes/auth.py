"""Sign-in, sign-out and the current user (server mode), and the administrators' views.

The browser reaches these through the BFF at /api/axiom/auth/*. A sign-in attempt is bound
to the browser that started it by a short-lived cookie, so a sign-in link made by someone
else cannot sign this browser in to their account (login CSRF). A completed sign-in always
issues a new session token and ends any session the browser already had (session
fixation). Accounts, administrators and sessions follow ``axiom_api.auth.identity``
(ADR-022).
"""

from __future__ import annotations

import datetime as dt
import logging
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, Query, Request, Response
from fastapi.responses import RedirectResponse
from pydantic import BaseModel
from sqlalchemy import delete, func, select
from sqlalchemy.orm import Session

from axiom_api import telemetry
from axiom_api.auth import audit, identity
from axiom_api.auth.access import cookie_name, is_admin
from axiom_api.auth.oidc import Identity, random_token, sha256_hex
from axiom_api.errors import ApiError
from axiom_api.persistence.db import session_scope, utcnow
from axiom_api.persistence.models import AuditEvent, AuthRequest, User, UserSession
from axiom_api.ratelimit import CLIENT_HEADER, client_key, redact
from axiom_api.routes.deps import AccessDep, PageParams
from axiom_api.schemas import Page
from axiom_api.state import AppState, get_session, get_state

log = logging.getLogger("axiom.auth")
router = APIRouter(tags=["auth"])
StateDep = Annotated[AppState, Depends(get_state)]
SessionDep = Annotated[Session, Depends(get_session)]
LOGIN_COOKIE = "axiom_login"
LOGIN_TTL = dt.timedelta(minutes=10)


class AuthConfig(BaseModel):
    mode: Literal["local", "oidc"]


class UserOut(BaseModel):
    id: str | None
    email: str | None
    name: str | None
    is_admin: bool


class MeOut(BaseModel):
    mode: Literal["local", "oidc"]
    user: UserOut


class SignedOut(BaseModel):
    signed_out: bool
    sessions_ended: int = 0
    # The identity provider's sign-out page, when it has one (AXIOM_OIDC_PROVIDER_LOGOUT).
    provider_logout_url: str | None = None


class SignOutRequest(BaseModel):
    # True: end every session of this account, on every device.
    everywhere: bool = False


class AdminUser(BaseModel):
    id: str
    email: str | None
    email_verified: bool
    name: str | None
    disabled: bool
    is_admin: bool
    created_at: dt.datetime
    last_login_at: dt.datetime | None


class AuditEventOut(BaseModel):
    seq: int
    at: dt.datetime
    user_id: str | None
    user: str | None
    action: str
    outcome: str
    status: int
    project_id: str | None
    target: dict[str, str]
    request_id: str | None


def safe_return_to(value: str | None) -> str:
    """Only paths on this site: no scheme, host, protocol-relative or backslash tricks."""
    if not value or not value.startswith("/") or value.startswith(("//", "/\\")):
        return "/projects"
    if any(c in value for c in "\\\r\n\t") or len(value) > 500:
        return "/projects"
    return value


def _require_server(state: AppState) -> None:
    if not state.settings.server_mode:
        raise ApiError(404, "not_found", "Sign-in is not used in local mode.")


def _cookie(
    response: Response, state: AppState, name: str, value: str, *, max_age: int, path: str
) -> None:
    response.set_cookie(
        name,
        value,
        max_age=max_age,
        path=path,
        secure=state.settings.secure_cookies,
        httponly=True,
        samesite="lax",
    )


@router.get("/auth/config", response_model=AuthConfig)
def auth_config(state: StateDep) -> AuthConfig:
    return AuthConfig(mode="oidc" if state.settings.server_mode else "local")


@router.get("/auth/login", response_class=RedirectResponse, status_code=302)
def login(
    state: StateDep, return_to: Annotated[str | None, Query(max_length=500)] = None
) -> RedirectResponse:
    _require_server(state)
    oidc = state.oidc()
    st, nonce, verifier, browser = random_token(), random_token(), random_token(48), random_token()
    url = oidc.authorization_url(st, nonce, verifier)
    with session_scope(state.sessions) as s:
        s.execute(delete(AuthRequest).where(AuthRequest.created_at < utcnow() - LOGIN_TTL))
        s.add(
            AuthRequest(
                state_hash=sha256_hex(st),
                browser_hash=sha256_hex(browser),
                nonce=nonce,
                code_verifier=verifier,
                return_to=safe_return_to(return_to),
            )
        )
    res = RedirectResponse(url, status_code=302)
    _cookie(
        res,
        state,
        LOGIN_COOKIE,
        browser,
        max_age=int(LOGIN_TTL.total_seconds()),
        path="/api/axiom/auth",
    )
    return res


def _fail(
    state: AppState, request: Request, reason: str, user_id: str | None = None
) -> RedirectResponse:
    telemetry.auth_failure("sign_in", reason)
    limiter = state.rate_limiter
    if limiter is not None and reason != "cancelled":  # the user chose to cancel: no attack
        client = client_key(request.headers.get(CLIENT_HEADER))
        if limiter.signin_failed(client):
            log.warning(
                "sign-in lock-out started",
                extra={
                    "fields": {"client": redact(client), "minutes": limiter.limits.lockout_minutes}
                },
            )
            # Only the start of a lock-out is recorded: the refused attempts that follow are
            # counted in metrics, so a flood of them cannot fill the audit trail.
            audit.record(
                state.sessions,
                audit.Event(
                    action="sign_in_lockout",
                    outcome="denied",
                    status=429,
                    target={
                        "client": redact(client),
                        "minutes": limiter.limits.lockout_minutes,
                    },
                    request_id=getattr(request.state, "request_id", None),
                ),
            )
    audit.record(
        state.sessions,
        audit.Event(
            action="sign_in",
            outcome="failed",
            status=401,
            user_id=user_id,
            target={"reason": reason},
            request_id=getattr(request.state, "request_id", None),
        ),
    )
    return RedirectResponse(f"/sign-in?error={reason}", status_code=302)


def _allowed(state: AppState, ident: Identity) -> bool:
    return identity.email_allowed(state.settings, ident.email, ident.email_verified)


@router.get("/auth/callback", response_class=RedirectResponse, status_code=302)
def callback(
    request: Request,
    state: StateDep,
    code: Annotated[str | None, Query(max_length=2048)] = None,
    st: Annotated[str | None, Query(alias="state", max_length=200)] = None,
    error: Annotated[str | None, Query(max_length=200)] = None,
) -> RedirectResponse:
    _require_server(state)
    if error or not code or not st:
        return _fail(state, request, "cancelled" if error == "access_denied" else "provider_error")
    with session_scope(state.sessions) as s:
        attempt = s.get(AuthRequest, sha256_hex(st))
        if attempt is not None:
            s.delete(attempt)  # usable once, whatever happens next
    browser = request.cookies.get(LOGIN_COOKIE)
    if attempt is None or attempt.created_at < utcnow() - LOGIN_TTL:
        return _fail(state, request, "expired")
    if not browser or sha256_hex(browser) != attempt.browser_hash:
        return _fail(state, request, "wrong_browser")
    try:
        ident = state.oidc().exchange(code, attempt.code_verifier, attempt.nonce)
    except ApiError as exc:
        return _fail(state, request, exc.code)
    if not _allowed(state, ident):
        return _fail(state, request, "not_allowed")
    token = random_token()
    now = utcnow()
    request_id = getattr(request.state, "request_id", None)
    previous = request.cookies.get(cookie_name(state.settings))
    created = False
    grant: identity.GrantDecision | None = None
    with session_scope(state.sessions) as s:
        # The account is the (issuer, subject) pair. A matching e-mail never links accounts.
        user = s.scalar(
            select(User).where(User.issuer == ident.issuer, User.subject == ident.subject)
        )
        if user is None:
            user = User(issuer=ident.issuer, subject=ident.subject)
            s.add(user)
            created = True
        user.email, user.email_verified, user.name = ident.email, ident.email_verified, ident.name
        if previous and len(previous) <= 200:
            identity.revoke_session_token(s, sha256_hex(previous))  # session fixation
        if user.disabled_at is not None:
            disabled_id = user.id
        else:
            disabled_id = None
            user.last_login_at = now
            s.flush()
            s.add(
                UserSession(
                    token_hash=sha256_hex(token),
                    user_id=user.id,
                    last_seen_at=now,
                    expires_at=now + dt.timedelta(hours=state.settings.session_max_hours),
                )
            )
            if state.settings.admin_provisioning == "sign_in":
                grant = identity.grant_admin(s, state.settings, user, by="sign_in")
        user_id = user.id
    if created:
        audit.record(
            state.sessions,
            audit.Event(
                action="account_created",
                outcome="ok",
                status=302,
                user_id=user_id,
                target={"email_verified": str(ident.email_verified).lower()},
                request_id=request_id,
            ),
        )
    if disabled_id is not None:
        return _fail(state, request, "disabled", disabled_id)
    if grant is not None and grant.outcome in ("granted", "refused"):
        audit.record(
            state.sessions,
            audit.Event(
                action="admin_grant",
                outcome="ok" if grant.outcome == "granted" else "denied",
                status=302,
                user_id=user_id,
                target={"by": "sign_in", **({"reason": grant.reason} if grant.reason else {})},
                request_id=request_id,
            ),
        )
        if grant.outcome == "refused":
            log.warning(
                "administrator grant refused at sign-in",
                extra={"fields": {"user_id": user_id, "reason": grant.reason}},
            )
    audit.record(
        state.sessions,
        audit.Event(
            action="sign_in",
            outcome="ok",
            status=302,
            user_id=user_id,
            request_id=request_id,
        ),
    )
    res = RedirectResponse(attempt.return_to, status_code=302)
    _cookie(
        res,
        state,
        cookie_name(state.settings),
        token,
        max_age=state.settings.session_max_hours * 3600,
        path="/",
    )
    res.delete_cookie(LOGIN_COOKIE, path="/api/axiom/auth")
    return res


@router.post("/auth/logout", response_model=SignedOut)
def logout(
    request: Request, response: Response, state: StateDep, body: SignOutRequest | None = None
) -> SignedOut:
    """End this browser's session (or, with ``everywhere``, all of the account's sessions).

    The cookie is cleared whatever its state. The provider's sign-out page is returned for the
    browser to visit next; Axiom's sessions are already ended either way.
    """
    if not state.settings.server_mode:
        return SignedOut(signed_out=False)
    everywhere = bool(body and body.everywhere)
    token = request.cookies.get(cookie_name(state.settings))
    user_id = None
    ended = 0
    if token and len(token) <= 200:
        with session_scope(state.sessions) as s:
            user_id = identity.revoke_session_token(s, sha256_hex(token))
            ended = 1 if user_id else 0
            if user_id and everywhere:
                ended += identity.revoke_sessions(s, user_id)
    provider = state.oidc().end_session_url() if user_id else None
    if user_id:
        audit.record(
            state.sessions,
            audit.Event(
                action="sign_out",
                outcome="ok",
                status=200,
                user_id=user_id,
                target={
                    "scope": "everywhere" if everywhere else "this_browser",
                    "sessions": str(ended),
                    "provider_logout": "yes" if provider else "no",
                },
                request_id=getattr(request.state, "request_id", None),
            ),
        )
    response.delete_cookie(cookie_name(state.settings), path="/")
    return SignedOut(signed_out=True, sessions_ended=ended, provider_logout_url=provider)


@router.get("/me", response_model=MeOut)
def me(state: StateDep, access: AccessDep) -> MeOut:
    p = access.principal
    return MeOut(
        mode="oidc" if state.settings.server_mode else "local",
        user=UserOut(id=p.user_id, email=p.email, name=p.name, is_admin=p.is_admin),
    )


@router.get("/admin/users", response_model=Page[AdminUser])
def admin_users(session: SessionDep, state: StateDep, page: PageParams) -> Page[AdminUser]:
    total = session.scalar(select(func.count()).select_from(User)) or 0
    rows = session.scalars(
        select(User).order_by(User.created_at, User.id).limit(page.limit).offset(page.offset)
    ).all()
    return Page[AdminUser](
        items=[
            AdminUser(
                id=u.id,
                email=u.email,
                email_verified=u.email_verified,
                name=u.name,
                disabled=u.disabled_at is not None,
                is_admin=is_admin(session, state.settings, u),
                created_at=u.created_at,
                last_login_at=u.last_login_at,
            )
            for u in rows
        ],
        total=total,
        limit=page.limit,
        offset=page.offset,
    )


def audit_page(session: Session, page: PageParams, project_id: str | None) -> Page[AuditEventOut]:
    base = select(AuditEvent)
    if project_id is not None:
        base = base.where(AuditEvent.project_id == project_id)
    total = session.scalar(select(func.count()).select_from(base.subquery())) or 0
    rows = session.scalars(
        base.order_by(AuditEvent.seq.desc()).limit(page.limit).offset(page.offset)
    ).all()
    ids = {e.user_id for e in rows if e.user_id}
    users = {u.id: u for u in session.scalars(select(User).where(User.id.in_(ids)))} if ids else {}
    return Page[AuditEventOut](
        items=[
            AuditEventOut(
                seq=e.seq,
                at=e.at,
                user_id=e.user_id,
                user=(users[e.user_id].email or users[e.user_id].name)
                if e.user_id in users
                else None,
                action=e.action,
                outcome=e.outcome,
                status=e.status,
                project_id=e.project_id,
                target={str(k): str(v) for k, v in e.target.items()},
                request_id=e.request_id,
            )
            for e in rows
        ],
        total=total,
        limit=page.limit,
        offset=page.offset,
    )


@router.get("/admin/audit", response_model=Page[AuditEventOut])
def admin_audit(session: SessionDep, page: PageParams) -> Page[AuditEventOut]:
    return audit_page(session, page, None)


__all__ = ["audit_page", "is_admin", "router"]
