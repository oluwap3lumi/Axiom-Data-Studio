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

    @app.exception_handler(Exception)
    async def _unexpected(request: Request, exc: Exception) -> JSONResponse:
        log.exception("unhandled error request_id=%s", _request_id(request))
        return error_response(request, 500, "internal_error", "An unexpected error occurred.")
