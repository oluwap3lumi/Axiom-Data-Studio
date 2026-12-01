"""Shared route dependencies: authentication and validated pagination."""

from __future__ import annotations

from typing import Annotated

from fastapi import Depends, Header, Query, Request

from axiom_api.errors import ApiError
from axiom_api.security import token_matches
from axiom_api.state import get_state

UUID_PATTERN = r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$"


def require_token(request: Request, authorization: Annotated[str | None, Header()] = None) -> None:
    expected = get_state(request).token
    presented = None
    if authorization and authorization.startswith("Bearer "):
        presented = authorization.removeprefix("Bearer ").strip()
    if not token_matches(presented, expected):
        raise ApiError(401, "unauthorized", "A valid service token is required.")


class Pagination:
    def __init__(
        self,
        limit: Annotated[int, Query(ge=1, le=200)] = 50,
        offset: Annotated[int, Query(ge=0, le=1_000_000)] = 0,
    ) -> None:
        self.limit = limit
        self.offset = offset


PageParams = Annotated[Pagination, Depends()]
