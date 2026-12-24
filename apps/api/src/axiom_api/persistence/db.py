"""SQLAlchemy engine/session setup for the metadata store.

SQLite (local mode, the default): WAL journal on local disk, foreign keys on, busy timeout,
short transactions. pysqlite's implicit transaction handling is replaced with explicit BEGIN
(SQLAlchemy documented recipe) so transactional semantics are predictable.

PostgreSQL (server mode, ``AXIOM_DATABASE_URL``): the same contract. Every write transaction
first takes one transaction-scoped advisory lock, so write transactions run one at a time
exactly as they do under SQLite's ``BEGIN IMMEDIATE``; the read-check-write code (unique names,
revision numbers, job claims, the audit hash chain) therefore keeps its guarantees. Reads do
not take the lock. Connections to a host other than this computer must use TLS with
certificate and host-name verification.
"""

from __future__ import annotations

import datetime as dt
import ssl
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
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


def make_postgres_engine(url: str, *, ca_file: str | None = None) -> Engine:
    """Engine for a PostgreSQL metadata database (pg8000 driver)."""
    from sqlalchemy.engine import make_url  # noqa: PLC0415

    parsed = make_url(url)
    if parsed.drivername not in ("postgresql", "postgresql+pg8000"):
        raise ValueError("AXIOM_DATABASE_URL must be a postgresql:// address")
    parsed = parsed.set(drivername="postgresql+pg8000")
    if parsed.query:
        raise ValueError(
            "AXIOM_DATABASE_URL must not carry query options; use AXIOM_DATABASE_CA_FILE for TLS"
        )
    connect_args: dict[str, Any] = {"timeout": 30}
    host = parsed.host or "localhost"
    if ca_file or host not in LOOPBACK:
        # verify-full: the server certificate must chain to a trusted CA and match the host.
        context = ssl.create_default_context(cafile=ca_file)
        context.minimum_version = ssl.TLSVersion.TLSv1_2
        connect_args["ssl_context"] = context
    engine = create_engine(
        parsed,
        connect_args=connect_args,
        pool_pre_ping=True,
        pool_size=5,
        max_overflow=5,
    )

    @event.listens_for(engine, "connect")
    def _on_connect(dbapi_connection: Any, _record: Any) -> None:
        cur = dbapi_connection.cursor()
        cur.execute("SET TIME ZONE 'UTC'")
        cur.execute("SET lock_timeout = '30s'")
        cur.close()
        dbapi_connection.commit()

    @event.listens_for(engine, "begin")
    def _on_begin(conn: Any) -> None:
        if conn.get_execution_options().get(IMMEDIATE_OPTION, False):
            conn.exec_driver_sql(f"SELECT pg_advisory_xact_lock({WRITE_LOCK_KEY})")

    return engine


def engine_for(settings: Settings) -> Engine:
    """The metadata engine: PostgreSQL if ``AXIOM_DATABASE_URL`` is set, else SQLite."""
    if settings.database_url:
        return make_postgres_engine(settings.database_url, ca_file=settings.database_ca_file)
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
