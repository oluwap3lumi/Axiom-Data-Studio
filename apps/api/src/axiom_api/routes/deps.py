"""Shared route dependencies: authentication and validated pagination."""

from __future__ import annotations

from typing import Annotated

from fastapi import Depends, Header, Query, Request

from axiom_api import observability, telemetry
from axiom_api.auth import audit
from axiom_api.auth.access import (
    LOCAL,
    Access,
    Principal,
    cookie_name,
    decide,
    principal_for_session,
    route_key,
)
from axiom_api.errors import ApiError
from axiom_api.persistence.db import begin_session, session_scope
from axiom_api.ratelimit import CLIENT_HEADER, client_key, retry_after
from axiom_api.security import token_matches
from axiom_api.state import get_state

UUID_PATTERN = r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$"


def require_token(request: Request, authorization: Annotated[str | None, Header()] = None) -> None:
    expected = get_state(request).token
    presented = None
    if authorization and authorization.startswith("Bearer "):
        presented = authorization.removeprefix("Bearer ").strip()
    if not token_matches(presented, expected):
        telemetry.auth_failure("service_token", "unauthorized")
        raise ApiError(401, "unauthorized", "A valid service token is required.")


SIGNIN_ROUTES = frozenset({"GET /auth/login", "GET /auth/callback"})


def rate_limit(request: Request) -> None:
    """ADR-019: runs after ``authorize``. Sign-in routes are limited per client address
    (with lock-out after failed sign-ins); everything a signed-in user does, per user."""
    limiter = get_state(request).rate_limiter
    if limiter is None:
        return
    access: Access | None = getattr(request.state, "access", None)
    key = route_key(request)
    if key in SIGNIN_ROUTES:
        refused = limiter.check_signin(client_key(request.headers.get(CLIENT_HEADER)))
        if refused is not None:
            reason, wait = refused
            message = (
                "Too many failed sign-ins from this address. Try again later."
                if reason == "locked_out"
                else "Too many sign-in attempts. Try again shortly."
            )
            raise ApiError(429, reason, message, headers={"Retry-After": retry_after(wait)})
        return
    if access is None or access.principal.local or access.principal.user_id is None:
        return
    user_wait = limiter.check_user(access.principal.user_id, write=request.method != "GET")
    if user_wait is not None:
        raise ApiError(
            429,
            "rate_limited",
            "Too many requests. Try again shortly.",
            headers={"Retry-After": retry_after(user_wait)},
        )


def authorize(request: Request) -> None:
    """Runs before every route except health. Local mode: one user who may do everything."""
    state = get_state(request)
    settings = state.settings
    key = route_key(request)
    if not settings.server_mode:
        request.state.access = Access(LOCAL, None, "owner", key)
        observability.project_id.set(request.path_params.get("project_id"))
        return
    principal: Principal | None = None
    token = request.cookies.get(cookie_name(settings))
    if token:
        try:
            with session_scope(state.sessions, write=True) as s:
                principal = principal_for_session(s, settings, token)
        except ApiError:
            principal = None
    params = dict(request.path_params)
    session = begin_session(state.sessions, write=False)
    try:
        request.state.access = decide(session, settings, principal, key, params)
        observability.project_id.set(request.state.access.project_id)
    except ApiError as exc:
        telemetry.auth_failure("session" if exc.status == 401 else "permission", exc.code)
        audit.record(
            state.sessions,
            audit.Event(
                action=key,
                outcome="denied",
                status=exc.status,
                user_id=principal.user_id if principal else None,
                target=params,
                request_id=getattr(request.state, "request_id", None),
            ),
        )
        raise
    finally:
        session.close()


def current_access(request: Request) -> Access:
    access = getattr(request.state, "access", None)
    if not isinstance(access, Access):
        raise RuntimeError("invariant violated: authorize did not run")
    return access


AccessDep = Annotated[Access, Depends(current_access)]


class Pagination:
    def __init__(
        self,
        limit: Annotated[int, Query(ge=1, le=200)] = 50,
        offset: Annotated[int, Query(ge=0, le=1_000_000)] = 0,
    ) -> None:
        self.limit = limit
        self.offset = offset


PageParams = Annotated[Pagination, Depends()]
