"""Common error envelope ``{code, message, request_id, details}`` and exception handlers.

Clients never receive stack traces or filesystem paths. Unexpected exceptions are logged
server-side with the request id and returned as a generic ``internal_error``.
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Any

from pydantic import BaseModel
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.requests import Request
from starlette.responses import JSONResponse

from axiom_engine.errors import EngineError

if TYPE_CHECKING:  # job processes import this module and have no use for FastAPI
    from fastapi import FastAPI

log = logging.getLogger("axiom.api")


class ErrorBody(BaseModel):
    code: str
    message: str
    request_id: str | None
    details: dict[str, Any] = {}


class ApiError(Exception):
    def __init__(
        self,
        status: int,
        code: str,
        message: str,
        details: dict[str, Any] | None = None,
        headers: dict[str, str] | None = None,
    ) -> None:
        super().__init__(message)
        self.status = status
        self.code = code
        self.message = message
        self.details = details or {}
        self.headers = headers or {}


def not_found(entity: str) -> ApiError:
    return ApiError(404, f"{entity}_not_found", f"The {entity.replace('_', ' ')} was not found.")


# ADR-023: SQLSTATE classes and codes that mean "the database cannot serve this now" (not a
# bug in the request): connection exceptions, too many connections, operator intervention,
# statement and lock timeouts.
UNAVAILABLE_SQLSTATE_CLASSES = ("08", "53", "57")
UNAVAILABLE_SQLSTATES = frozenset({"55P03"})


def sqlstate(exc: BaseException) -> str | None:
    """The PostgreSQL SQLSTATE of a pg8000 error wrapped by SQLAlchemy, if there is one."""
    orig = getattr(exc, "orig", None)
    args = getattr(orig, "args", ())
    if args and isinstance(args[0], dict):
        code = args[0].get("C")
        return code if isinstance(code, str) else None
    return None


def database_unavailable(exc: BaseException) -> bool:
    """Whether ``exc`` is a database outage, pool exhaustion or timeout (answered with 503)."""
    from sqlalchemy import exc as sa  # noqa: PLC0415

    if isinstance(exc, sa.TimeoutError | sa.DisconnectionError | sa.InterfaceError):
        return True
    if isinstance(exc, sa.DBAPIError):
        if exc.connection_invalidated:
            return True
        code = sqlstate(exc)
        if code is not None:
            return code[:2] in UNAVAILABLE_SQLSTATE_CLASSES or code in UNAVAILABLE_SQLSTATES
        return isinstance(exc, sa.OperationalError)
    return False


def log_database_unavailable(where: str, exc: BaseException) -> None:
    """Log an outage without its message: messages can name hosts, roles or statements."""
    log.warning(
        "database unavailable",
        extra={"fields": {"where": where, "error": type(exc).__name__, "sqlstate": sqlstate(exc)}},
    )


ENGINE_ERROR_STATUS = {
    "upload_too_large": 413,
    "artifact_missing": 410,
}


def _request_id(request: Request) -> str | None:
    rid = getattr(request.state, "request_id", None)
    return rid if isinstance(rid, str) else None


def error_response(
    request: Request, status: int, code: str, message: str, details: dict[str, Any] | None = None
) -> JSONResponse:
    body = ErrorBody(
        code=code, message=message, request_id=_request_id(request), details=details or {}
    )
    return JSONResponse(status_code=status, content=body.model_dump())


def install_handlers(app: FastAPI) -> None:
    from fastapi.exceptions import RequestValidationError  # noqa: PLC0415

    @app.exception_handler(ApiError)
    async def _api_error(request: Request, exc: ApiError) -> JSONResponse:
        res = error_response(request, exc.status, exc.code, exc.message, exc.details)
        res.headers.update(exc.headers)
        return res

    @app.exception_handler(EngineError)
    async def _engine_error(request: Request, exc: EngineError) -> JSONResponse:
        status = ENGINE_ERROR_STATUS.get(exc.code, 422)
        return error_response(request, status, exc.code, exc.message, exc.details)

    @app.exception_handler(RequestValidationError)
    async def _validation(request: Request, exc: RequestValidationError) -> JSONResponse:
        errors = [
            {
                "loc": [str(p) for p in e.get("loc", ())],
                "msg": str(e.get("msg", "")),
                "type": e.get("type"),
            }
            for e in exc.errors()[:50]
        ]
        return error_response(
            request, 422, "validation_error", "The request is invalid.", {"errors": errors}
        )

    @app.exception_handler(StarletteHTTPException)
    async def _http(request: Request, exc: StarletteHTTPException) -> JSONResponse:
        code = {404: "not_found", 405: "method_not_allowed"}.get(exc.status_code, "http_error")
        return error_response(request, exc.status_code, code, str(exc.detail))

    from sqlalchemy.exc import DBAPIError  # noqa: PLC0415
    from sqlalchemy.exc import TimeoutError as PoolTimeoutError  # noqa: PLC0415

    async def _database(request: Request, exc: Exception) -> JSONResponse:
        """ADR-023: outages, pool exhaustion and timeouts are a 503 with a fixed message; the
        driver's message (which can name hosts and roles) stays out of the answer and log."""
        if isinstance(exc, PoolTimeoutError):  # raised by the pool: no engine event fires
            from axiom_api.telemetry import DB_ERRORS  # noqa: PLC0415

            DB_ERRORS.inc(kind="pool_timeout")
        if not database_unavailable(exc):
            log.exception("unhandled database error request_id=%s", _request_id(request))
            return error_response(request, 500, "internal_error", "An unexpected error occurred.")
        log_database_unavailable(f"request {_request_id(request)}", exc)
        res = error_response(
            request,
            503,
            "database_unavailable",
            "The metadata database is unavailable; try again shortly.",
        )
        res.headers["Retry-After"] = "5"
        return res

    app.add_exception_handler(DBAPIError, _database)
    app.add_exception_handler(PoolTimeoutError, _database)

    @app.exception_handler(Exception)
    async def _unexpected(request: Request, exc: Exception) -> JSONResponse:
        log.exception("unhandled error request_id=%s", _request_id(request))
        return error_response(request, 500, "internal_error", "An unexpected error occurred.")
