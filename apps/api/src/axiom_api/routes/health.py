"""Liveness/readiness. Unauthenticated; reveals no secrets or paths."""

from __future__ import annotations

from fastapi import APIRouter, Request
from sqlalchemy import text

from axiom_api import __version__
from axiom_api.errors import ApiError, ErrorBody, log_database_unavailable
from axiom_api.persistence.migrate import current_revision
from axiom_api.schemas import HealthOut
from axiom_api.state import get_state

router = APIRouter(tags=["health"])


@router.get(
    "/health",
    response_model=HealthOut,
    responses={503: {"model": ErrorBody, "description": "The metadata database is unavailable"}},
)
def health(request: Request) -> HealthOut:
    state = get_state(request)
    try:
        with state.engine.connect() as conn:
            conn.execute(text("SELECT 1"))
        revision = current_revision(state.engine)
    except Exception as exc:  # noqa: BLE001 - any failure means "unavailable"
        # ADR-023: a fixed answer; the cause (host, role, driver message) goes to the log only.
        log_database_unavailable("health", exc)
        raise ApiError(
            503,
            "database_unavailable",
            "The metadata database is unavailable.",
            headers={"Retry-After": "5"},
        ) from None
    return HealthOut(
        status="ok",
        version=__version__,
        database="ok",
        schema_revision=revision,
    )
