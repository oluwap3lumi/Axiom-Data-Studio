"""SQLAlchemy engine/session setup for the metadata store.

SQLite (local mode, the default): WAL journal on local disk, foreign keys on, busy timeout,
short transactions. pysqlite's implicit transaction handling is replaced with explicit BEGIN
(SQLAlchemy documented recipe) so transactional semantics are predictable.

PostgreSQL (server mode, ``AXIOM_DATABASE_URL``): the same contract. Every write transaction
first takes one transaction-scoped advisory lock, so write transactions run one at a time
exactly as they do under SQLite's ``BEGIN IMMEDIATE``; the read-check-write code (unique names,
revision numbers, job claims, the audit hash chain) therefore keeps its guarantees. Reads do
not take the lock.

ADR-023: every PostgreSQL connection uses TLS 1.2+ with certificate and host-name verification
(verify-full) against the system trust store or ``AXIOM_DATABASE_CA_FILE``; plaintext is used
only for a database on this computer and only with AXIOM_DATABASE_ALLOW_LOOPBACK_PLAINTEXT=1.
Engines never put statement parameters into error messages or logs (``hide_parameters``).
"""

from __future__ import annotations

import datetime as dt
import ssl
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

from sqlalchemy import Engine, create_engine, event
from sqlalchemy.orm import Session, sessionmaker

if TYPE_CHECKING:
    from axiom_api.settings import Settings

BUSY_TIMEOUT_MS = 5000
IMMEDIATE_OPTION = "axiom_immediate"
# Arbitrary fixed key of the advisory lock that serialises write transactions on PostgreSQL.
WRITE_LOCK_KEY = 0x41584D01
LOOPBACK = frozenset({"127.0.0.1", "::1", "localhost"})
LOCK_TIMEOUT_S = 30
PURPOSES = ("api", "runner", "job", "admin", "migrate")


@dataclass(frozen=True)
class PgOptions:
    """Connection, TLS and pool options of one PostgreSQL engine (ADR-023)."""

    ca_file: str | None = None
    allow_loopback_plaintext: bool = False
    pool_size: int = 5
    max_overflow: int = 5
    pool_timeout_s: int = 30
    pool_recycle_s: int = 1800
    timeout_s: int = 30
    statement_timeout_s: int = 25
    idle_transaction_timeout_s: int = 0
    application_name: str = "axiom"

    @classmethod
    def for_purpose(cls, settings: Settings, purpose: str) -> PgOptions:
        if purpose not in PURPOSES:
            raise ValueError(f"unknown database purpose {purpose!r}")
        opts = cls(
            ca_file=settings.database_ca_file,
            allow_loopback_plaintext=settings.database_allow_loopback_plaintext,
            pool_size=settings.database_pool_size,
            max_overflow=settings.database_max_overflow,
            pool_timeout_s=settings.database_pool_timeout_s,
            pool_recycle_s=settings.database_pool_recycle_s,
            timeout_s=settings.database_timeout_s,
            statement_timeout_s=settings.database_statement_timeout_s,
            idle_transaction_timeout_s=settings.database_idle_transaction_timeout_s,
            application_name=f"axiom-{purpose}",
        )
        if purpose == "job":  # one job, a handful of short sessions
            return _replace(opts, pool_size=1, max_overflow=1)
        if purpose == "migrate":  # DDL on large tables may run long; one connection
            return _replace(
                opts, pool_size=1, max_overflow=1, timeout_s=3600, statement_timeout_s=0
            )
        return opts


def _replace(opts: PgOptions, **changes: Any) -> PgOptions:
    from dataclasses import replace  # noqa: PLC0415

    return replace(opts, **changes)


def tls_context(ca_file: str | None) -> ssl.SSLContext:
    """verify-full: the server certificate must chain to a trusted CA and match the host."""
    context = ssl.create_default_context(cafile=ca_file)
    context.minimum_version = ssl.TLSVersion.TLSv1_2
    context.check_hostname = True
    context.verify_mode = ssl.CERT_REQUIRED
    return context


def utcnow() -> dt.datetime:
    return dt.datetime.now(dt.UTC)


def new_id() -> str:
    return str(uuid.uuid4())


def make_engine(database_path: Path) -> Engine:
    database_path.parent.mkdir(parents=True, exist_ok=True)
    engine = create_engine(
        f"sqlite:///{database_path.as_posix()}",
        connect_args={"timeout": BUSY_TIMEOUT_MS / 1000, "check_same_thread": False},
    )

    @event.listens_for(engine, "connect")
    def _on_connect(dbapi_connection: Any, _record: Any) -> None:
        dbapi_connection.isolation_level = None  # we emit BEGIN ourselves
        cur = dbapi_connection.cursor()
        cur.execute("PRAGMA journal_mode=WAL")
        cur.execute("PRAGMA foreign_keys=ON")
        cur.execute(f"PRAGMA busy_timeout={BUSY_TIMEOUT_MS}")
        cur.execute("PRAGMA synchronous=NORMAL")
        cur.close()

    @event.listens_for(engine, "begin")
    def _on_begin(conn: Any) -> None:
        # Write transactions take the write lock up front (waiting under busy_timeout).
        # A deferred transaction that reads and then writes gets SQLITE_BUSY immediately in
        # WAL mode if another connection committed meanwhile; busy_timeout cannot help there.
        immediate = conn.get_execution_options().get(IMMEDIATE_OPTION, False)
        conn.exec_driver_sql("BEGIN IMMEDIATE" if immediate else "BEGIN")

    return engine


def make_postgres_engine(url: str, opts: PgOptions | None = None) -> Engine:
    """Engine for a PostgreSQL metadata database (pg8000 driver)."""
    from sqlalchemy.engine import make_url  # noqa: PLC0415

    opts = opts or PgOptions()
    parsed = make_url(url)
    if parsed.drivername not in ("postgresql", "postgresql+pg8000"):
        raise ValueError("AXIOM_DATABASE_URL must be a postgresql:// address")
    parsed = parsed.set(drivername="postgresql+pg8000")
    if parsed.query:
        raise ValueError(
            "AXIOM_DATABASE_URL must not carry query options; use AXIOM_DATABASE_CA_FILE for TLS"
        )
    host = parsed.host or ""
    if not host:
        raise ValueError("AXIOM_DATABASE_URL must name a host")
    connect_args: dict[str, Any] = {
        "timeout": opts.timeout_s,
        "application_name": opts.application_name,
    }
    plaintext = host in LOOPBACK and opts.allow_loopback_plaintext and not opts.ca_file
    # pg8000 reads ssl_context=None as "try TLS without verifying it, else plaintext": never
    # left unset. A context means verified TLS or no connection ("Server refuses SSL").
    connect_args["ssl_context"] = False if plaintext else tls_context(opts.ca_file)
    engine = create_engine(
        parsed,
        connect_args=connect_args,
        pool_pre_ping=True,  # a connection the server or a proxy closed is replaced, not used
        pool_size=opts.pool_size,
        max_overflow=opts.max_overflow,
        pool_timeout=opts.pool_timeout_s,
        pool_recycle=opts.pool_recycle_s,
        hide_parameters=True,  # parameters may hold tokens or row values: never in messages
    )
    settings_sql = [
        "SET TIME ZONE 'UTC'",
        f"SET lock_timeout = '{LOCK_TIMEOUT_S}s'",
        f"SET statement_timeout = '{int(opts.statement_timeout_s)}s'",
        f"SET idle_in_transaction_session_timeout = '{int(opts.idle_transaction_timeout_s)}s'",
    ]

    @event.listens_for(engine, "connect")
    def _on_connect(dbapi_connection: Any, _record: Any) -> None:
        cur = dbapi_connection.cursor()
        for statement in settings_sql:  # integers only: no outside text reaches these
            cur.execute(statement)
        cur.close()
        dbapi_connection.commit()

    @event.listens_for(engine, "begin")
    def _on_begin(conn: Any) -> None:
        if conn.get_execution_options().get(IMMEDIATE_OPTION, False):
            conn.exec_driver_sql(f"SELECT pg_advisory_xact_lock({WRITE_LOCK_KEY})")

    return engine


def engine_for(settings: Settings, purpose: str = "api") -> Engine:
    """The metadata engine: PostgreSQL if ``AXIOM_DATABASE_URL`` is set, else SQLite.
    Statements are timed and database errors counted (ADR-027)."""
    from axiom_api.telemetry import instrument_engine  # noqa: PLC0415 - import cycle

    if settings.database_url:
        engine = make_postgres_engine(
            settings.database_url, PgOptions.for_purpose(settings, purpose)
        )
    else:
        engine = make_engine(settings.database_path)
    instrument_engine(engine, settings.db_slow_query_ms)
    return engine


def migration_engine_for(settings: Settings) -> Engine:
    """The engine that may change the schema: AXIOM_DATABASE_MIGRATION_URL (the owner role)
    if set, else AXIOM_DATABASE_URL; SQLite in local mode."""
    url = settings.database_migration_url or settings.database_url
    if url:
        return make_postgres_engine(url, PgOptions.for_purpose(settings, "migrate"))
    return make_engine(settings.database_path)


def is_postgres(engine: Engine) -> bool:
    return engine.dialect.name == "postgresql"


def make_session_factory(engine: Engine) -> sessionmaker[Session]:
    return sessionmaker(bind=engine, expire_on_commit=False)


def begin_session(factory: sessionmaker[Session], *, write: bool) -> Session:
    """A session whose every transaction (including after commits) is IMMEDIATE if ``write``."""
    if not write:
        return factory()
    bind = factory.kw["bind"]
    return factory(bind=bind.execution_options(**{IMMEDIATE_OPTION: True}))


@contextmanager
def session_scope(factory: sessionmaker[Session], *, write: bool = True) -> Iterator[Session]:
    """Transactional scope. ``write=True`` (default) starts with BEGIN IMMEDIATE."""
    session = begin_session(factory, write=write)
    try:
        yield session
        session.commit()
    except BaseException:
        session.rollback()
        raise
    finally:
        session.close()
