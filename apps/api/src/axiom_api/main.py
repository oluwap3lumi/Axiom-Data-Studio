"""FastAPI application factory and loopback-only server entry point."""

from __future__ import annotations

import logging
import sys
import uuid
from collections.abc import Awaitable, Callable

import uvicorn
from fastapi import Depends, FastAPI, Request, Response
from starlette.concurrency import run_in_threadpool
from starlette.middleware.trustedhost import TrustedHostMiddleware

from axiom_api import __version__
from axiom_api.auth import audit
from axiom_api.errors import install_handlers
from axiom_api.routes import (
    analysis,
    artifacts,
    auth,
    connectors,
    copilot,
    datasets,
    decisions,
    exports,
    health,
    jobs,
    members,
    models,
    projects,
    qualitative,
    reports,
    schedules,
    sql,
    workflows,
)
from axiom_api.routes.deps import authorize, require_token
from axiom_api.settings import LOOPBACK_HOSTS, Settings
from axiom_api.state import AppState

API_PREFIX = "/api/v1"


def create_app(settings: Settings | None = None, state: AppState | None = None) -> FastAPI:
    settings = settings or Settings.from_env()
    app = FastAPI(
        title="Axiom Data Studio API",
        version=__version__,
        openapi_url=f"{API_PREFIX}/openapi.json",
        docs_url=None,
        redoc_url=None,
    )
    app.state.axiom = state or AppState.build(settings)
    install_handlers(app)

    # No CORS middleware: browsers never call this API directly (the BFF does).
    app.add_middleware(TrustedHostMiddleware, allowed_hosts=list(settings.allowed_hosts))

    @app.middleware("http")
    async def request_id(
        request: Request, call_next: Callable[[Request], Awaitable[Response]]
    ) -> Response:
        rid = uuid.uuid4().hex
        request.state.request_id = rid
        response = await call_next(request)
        response.headers["X-Request-ID"] = rid
        response.headers["Cache-Control"] = "no-store"
        await _audit_success(request, response, rid)
        return response

    app.include_router(health.router, prefix=API_PREFIX)
    guards = [Depends(require_token), Depends(authorize)]
    for module in (
        auth,
        members,
        projects,
        jobs,
        datasets,
        artifacts,
        workflows,
        sql,
        analysis,
        models,
        qualitative,
        decisions,
        exports,
        reports,
        schedules,
        connectors,
        copilot,
    ):
        app.include_router(module.router, prefix=API_PREFIX, dependencies=guards)
    return app


async def _audit_success(request: Request, response: Response, rid: str) -> None:
    """Server mode: record every change and every download that was allowed."""
    access = getattr(request.state, "access", None)
    state = request.app.state.axiom
    if access is None or access.principal.local or not state.settings.server_mode:
        return
    downloads = request.method == "GET" and not response.headers.get("content-type", "").startswith(
        "application/json"
    )
    audit_read = access.key.endswith("/audit")
    if request.method == "GET" and not (downloads or audit_read):
        return
    if access.key.startswith(("GET /auth/", "POST /auth/")):
        return  # sign-in and sign-out record their own events
    event = audit.Event(
        action=access.key,
        outcome="ok" if response.status_code < 400 else "failed",
        status=response.status_code,
        user_id=access.principal.user_id,
        project_id=access.project_id,
        target=dict(request.path_params),
        request_id=rid,
    )
    if audit.handoff(request.state).submit(event):
        await run_in_threadpool(audit.record_safely, state.sessions, event)


def run() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    settings = Settings.from_env()
    if settings.api_host not in LOOPBACK_HOSTS:
        sys.stderr.write("Refusing to bind the local API to a non-loopback address.\n")
        raise SystemExit(2)
    uvicorn.run(
        create_app(settings),
        host=settings.api_host,
        port=settings.api_port,
        log_level="info",
        access_log=False,
    )
