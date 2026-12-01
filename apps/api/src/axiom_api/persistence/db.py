"""SQLAlchemy engine/session setup for the local SQLite metadata store.

WAL journal on local disk, foreign keys on, busy timeout, short transactions.
pysqlite's implicit transaction handling is replaced with explicit BEGIN (SQLAlchemy
documented recipe) so transactional semantics are predictable.
"""

from __future__ import annotations

import datetime as dt
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from sqlalchemy import Engine, create_engine, event
from sqlalchemy.orm import Session, sessionmaker

BUSY_TIMEOUT_MS = 5000
IMMEDIATE_OPTION = "axiom_immediate"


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
