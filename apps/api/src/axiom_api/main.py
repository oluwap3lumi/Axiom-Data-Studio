"""FastAPI application factory and loopback-only server entry point."""

from __future__ import annotations

import logging
import sys
import time
import uuid
from collections.abc import Awaitable, Callable

import uvicorn
from fastapi import Depends, FastAPI, Request, Response
from starlette.concurrency import run_in_threadpool
from starlette.middleware.trustedhost import TrustedHostMiddleware

from axiom_api import __version__, observability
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
    ops,
    projects,
    qualitative,
    reports,
    schedules,
    signatures,
    sql,
    workflows,
)
from axiom_api.routes.deps import authorize, rate_limit, require_token
from axiom_api.settings import LOOPBACK_HOSTS, Settings
from axiom_api.state import AppState

API_PREFIX = "/api/v1"
request_log = logging.getLogger("axiom.request")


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
        token = observability.request_id.set(rid)
        # ADR-027: the proxy's request id (or a W3C traceparent) joins this request's log
        # lines to the proxy's and to the jobs it queues. Validated: 32 hex digits only.
        trace = observability.incoming_trace_id(
            request.headers.get("x-request-id"), request.headers.get("traceparent")
        )
        trace_token = observability.trace_id.set(trace)
        project_token = observability.project_id.set(None)
        started = time.perf_counter()
        status = 500
        try:
            response = await call_next(request)
            status = response.status_code
            response.headers["X-Request-ID"] = rid
            response.headers["X-Trace-ID"] = trace
            response.headers["Cache-Control"] = "no-store"
            await _audit_success(request, response, rid)
            return response
        finally:
            elapsed = time.perf_counter() - started
            # The route template (/datasets/{dataset_id}), never the path with its values.
            route = str(getattr(request.scope.get("route"), "path", "unmatched"))
            request.app.state.axiom.http_metrics.record(request.method, route, status, elapsed)
            request_log.info(
                "request",
                extra={
                    "fields": {
                        "method": request.method,
                        "route": route,
                        "status": status,
                        "duration_ms": round(elapsed * 1000, 1),
                    }
                },
            )
            observability.project_id.reset(project_token)
            observability.trace_id.reset(trace_token)
            observability.request_id.reset(token)

    app.include_router(health.router, prefix=API_PREFIX)
    app.include_router(ops.router, prefix=API_PREFIX)  # own checks: readiness, metrics token
    guards = [Depends(require_token), Depends(authorize), Depends(rate_limit)]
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
        signatures,
        schedules,
        connectors,
        copilot,
    ):
        app.include_router(module.router, prefix=API_PREFIX, dependencies=guards)
    return app


async def _audit_success(request: Request, response: Response, rid: str) -> None:
    """Server mode: record every change, download and row-data read that was allowed."""
    access = getattr(request.state, "access", None)
    state = request.app.state.axiom
    if access is None or access.principal.local or not state.settings.server_mode:
        return
    downloads = request.method == "GET" and not response.headers.get("content-type", "").startswith(
        "application/json"
    )
    audit_read = access.key.endswith("/audit")
    data_read = access.key in audit.DATA_READ_ROUTES
    if request.method == "GET" and not (downloads or audit_read or data_read):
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
    settings = Settings.from_env()
    observability.configure_logging(settings, "api")
    if settings.api_host not in LOOPBACK_HOSTS:
        sys.stderr.write("Refusing to bind the local API to a non-loopback address.\n")
        raise SystemExit(2)
    uvicorn.run(
        create_app(settings),
        host=settings.api_host,
        port=settings.api_port,
        log_level="info",
        log_config=None,  # keep Axiom's logging (JSON in server mode)
        access_log=False,
        # ADR-021: nothing in the API trusts X-Forwarded-*; the BFF passes the client address
        # in its own header, accepted only with the service token (ADR-019).
        proxy_headers=False,
        forwarded_allow_ips="",
    )
