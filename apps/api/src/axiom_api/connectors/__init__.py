"""Read-only database and REST connectors (P8.4). See ADR-016."""

from __future__ import annotations

from typing import Any
from urllib.parse import urlsplit

from axiom_api.connectors.netguard import NetPolicy, endpoints
from axiom_api.settings import Settings
from axiom_engine.errors import EngineError


def net_policy(settings: Settings) -> NetPolicy:
    """Where this deployment's connectors may connect (see ``netguard``)."""
    reserved = endpoints(
        [
            settings.database_url.replace("+pg8000", "") if settings.database_url else None,
            (
                settings.database_migration_url.replace("+pg8000", "")
                if settings.database_migration_url
                else None
            ),
            settings.s3_endpoint or None,
            f"http://{settings.api_host}:{settings.api_port}",
        ],
        {"postgresql": 5432, "https": 443, "http": 80},
    )
    return NetPolicy(
        allow_private=not settings.server_mode,
        allowed=settings.connector_allowed_hosts,
        reserved=reserved,
    )


def connection_port(config: dict[str, Any]) -> int:
    """The TCP port a stored connection config connects to."""
    kind = config.get("kind")
    if kind in ("postgresql", "sqlserver"):
        return int(config["port"])
    if kind == "rest":
        parts = urlsplit(str(config["base_url"]))
        return parts.port or (443 if parts.scheme == "https" else 80)
    raise EngineError("connection_invalid", "The connection has an unknown kind.")
