"""Liveness/readiness. Unauthenticated; reveals no secrets or paths."""

from __future__ import annotations

from fastapi import APIRouter, Request
from sqlalchemy import text

from axiom_api import __version__
from axiom_api.persistence.migrate import current_revision
from axiom_api.schemas import HealthOut
from axiom_api.state import get_state

router = APIRouter(tags=["health"])


@router.get("/health", response_model=HealthOut)
def health(request: Request) -> HealthOut:
    state = get_state(request)
    with state.engine.connect() as conn:
        conn.execute(text("SELECT 1"))
    return HealthOut(
        status="ok",
        version=__version__,
        database="ok",
        schema_revision=current_revision(state.engine),
    )
