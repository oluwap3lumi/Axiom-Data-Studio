"""Application state shared by routes (constructed once per process)."""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass, field
from typing import Any

from sqlalchemy import Engine
from sqlalchemy.orm import Session, sessionmaker
from starlette.requests import Request  # not FastAPI: each job process imports this module

from axiom_api.observability import HttpMetrics
from axiom_api.persistence.db import begin_session, engine_for, is_postgres, make_session_factory
from axiom_api.ratelimit import Limits, RateLimiter
from axiom_api.security import ensure_service_token, token_matches
from axiom_api.settings import Settings
from axiom_engine.execution.context import ResourceLimits
from axiom_engine.storage.local import LocalArtifactStore


@dataclass
class AppState:
    settings: Settings
    engine: Engine
    sessions: sessionmaker[Session]
    store: LocalArtifactStore
    token: str
    ai_provider: Any = None  # copilot provider, created on first use only
    oidc_client: Any = None  # server mode sign-in client, created on first use only
    http_metrics: HttpMetrics = field(default_factory=HttpMetrics)  # this process only
    # ADR-019: None when rate limits are off ("auto" = on in server mode only).
    rate_limiter: RateLimiter | None = field(init=False, default=None)

    def __post_init__(self) -> None:
        s = self.settings
        if s.rate_limit == "on" or (s.rate_limit == "auto" and s.server_mode):
            self.rate_limiter = RateLimiter(
                Limits(
                    reads_per_minute=s.rate_limit_reads_per_minute,
                    writes_per_minute=s.rate_limit_writes_per_minute,
                    signin_per_minute=s.rate_limit_signin_per_minute,
                    lockout_failures=s.signin_lockout_failures,
                    lockout_minutes=s.signin_lockout_minutes,
                )
            )

    def oidc(self) -> Any:
        if self.oidc_client is None:
            from axiom_api.auth.oidc import OidcClient  # noqa: PLC0415 - server mode only

            self.oidc_client = OidcClient(self.settings)
        return self.oidc_client

    @property
    def limits(self) -> ResourceLimits:
        return ResourceLimits(
            threads=self.settings.duckdb_threads, memory_limit=self.settings.duckdb_memory_limit
        )

    @classmethod
    def build(cls, settings: Settings, *, migrate: bool = True, purpose: str = "api") -> AppState:
        settings.home.mkdir(parents=True, exist_ok=True)
        engine = engine_for(settings, purpose)
        try:
            prepare_database(engine, settings, migrate=migrate)
        except BaseException:
            engine.dispose()
            raise
        remote = None
        if settings.object_store:
            from axiom_api.objectstore import S3BlobRemote  # noqa: PLC0415 - server only

            remote = S3BlobRemote(settings)
            if migrate:  # API and runner start-up: refuse a broken or exposed bucket (ADR-024)
                remote.verify_bucket()
        token = ensure_service_token(settings)
        if settings.metrics_token and token_matches(settings.metrics_token, token):
            # The BFF sends the service token on every request; the same value would let any
            # signed-in browser read /metrics through it (ADR-021).
            raise ValueError("AXIOM_METRICS_TOKEN must differ from the service token")
        return cls(
            settings=settings,
            engine=engine,
            sessions=make_session_factory(engine),
            store=LocalArtifactStore(settings.home, remote),
            token=token,
        )


def prepare_database(engine: Engine, settings: Settings, *, migrate: bool) -> None:
    """ADR-023: check the database role, then migrate (``startup``) or require the current
    schema (``external``). Job processes (``migrate=False``) skip both."""
    if not migrate:
        return
    # Slow to import, and job processes never migrate.
    from axiom_api.persistence.migrate import require_current, upgrade  # noqa: PLC0415

    if not is_postgres(engine):
        upgrade(engine)
        return
    from axiom_api.persistence.pg_roles import check_role  # noqa: PLC0415

    external = settings.database_migrations == "external"
    check_role(engine, separated=external)
    if external:
        require_current(engine)
    else:
        upgrade(engine)


def get_state(request: Request) -> AppState:
    state = request.app.state.axiom
    if not (isinstance(state, AppState)):
        raise RuntimeError("invariant violated: isinstance(state, AppState)")
    return state


READ_ONLY_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})


def get_session(request: Request) -> Iterator[Session]:
    """Per-request session: deferred for reads, BEGIN IMMEDIATE for mutations."""
    state = get_state(request)
    write = request.method not in READ_ONLY_METHODS
    tracker = None
    if write and state.settings.server_mode:
        from axiom_api.auth.audit import handoff  # noqa: PLC0415

        tracker = handoff(request.state)
        tracker.session_opened()
    session = begin_session(state.sessions, write=write)
    try:
        yield session
        session.commit()
    except BaseException:
        session.rollback()
        raise
    finally:
        session.close()
        if tracker is not None:
            event = tracker.session_closed()
            if event is not None:
                from axiom_api.auth.audit import record_safely  # noqa: PLC0415

                record_safely(state.sessions, event)
