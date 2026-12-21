"""FastAPI application factory and loopback-only server entry point."""

from __future__ import annotations

import logging
import sys
import uuid
from collections.abc import Awaitable, Callable

import uvicorn
from fastapi import Depends, FastAPI, Request, Response
from starlette.middleware.trustedhost import TrustedHostMiddleware

from axiom_api import __version__
from axiom_api.errors import install_handlers
from axiom_api.routes import (
    analysis,
    artifacts,
    copilot,
    datasets,
    decisions,
    exports,
    health,
    jobs,
    models,
    projects,
    qualitative,
    reports,
    schedules,
    sql,
    workflows,
)
from axiom_api.routes.deps import require_token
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
        return response

    app.include_router(health.router, prefix=API_PREFIX)
    auth = [Depends(require_token)]
    for module in (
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
        copilot,
    ):
        app.include_router(module.router, prefix=API_PREFIX, dependencies=auth)
    return app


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
