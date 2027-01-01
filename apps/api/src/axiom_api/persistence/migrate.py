"""Programmatic Alembic migrations (no alembic.ini needed; works from any CWD).

``axiom-migrate``            upgrade to this version's schema, then (PostgreSQL) re-apply the
                             app and worker roles' table privileges (ADR-023)
``axiom-migrate --check``    exit 0 if the schema is current, 1 if it is not; changes nothing

On PostgreSQL every upgrade holds a session advisory lock, so two processes starting at the
same time (API and runner in ``startup`` mode, or two deploy jobs) migrate one after the other
instead of racing; each migration runs in its own transaction (``transaction_per_migration``),
so a failed migration leaves the schema at the previous revision and can simply be re-run.
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

from alembic import command
from alembic.config import Config
from alembic.runtime.migration import MigrationContext
from alembic.script import ScriptDirectory
from sqlalchemy import Engine

from axiom_api.persistence.db import is_postgres, migration_engine_for
from axiom_api.security import ensure_service_token
from axiom_api.settings import Settings

MIGRATIONS_DIR = Path(__file__).parent / "migrations"
# Arbitrary fixed key of the session advisory lock held while migrating.
MIGRATE_LOCK_KEY = 0x41584D02


class SchemaNotCurrentError(RuntimeError):
    pass


def _config(engine: Engine) -> Config:
    cfg = Config()
    cfg.set_main_option("script_location", str(MIGRATIONS_DIR))
    cfg.attributes["engine"] = engine
    return cfg


def upgrade(engine: Engine) -> None:
    if not is_postgres(engine):
        command.upgrade(_config(engine), "head")
        return
    lock = engine.connect()
    try:
        # Wait as long as another migration takes; the connection is discarded afterwards,
        # so the changed lock_timeout never reaches a pooled connection.
        lock.exec_driver_sql("SET lock_timeout = 0")
        lock.exec_driver_sql(f"SELECT pg_advisory_lock({MIGRATE_LOCK_KEY})")
        lock.commit()
        command.upgrade(_config(engine), "head")
        lock.exec_driver_sql(f"SELECT pg_advisory_unlock({MIGRATE_LOCK_KEY})")
        lock.commit()
    finally:
        lock.invalidate()
        lock.close()


def head_revision() -> str | None:
    cfg = Config()
    cfg.set_main_option("script_location", str(MIGRATIONS_DIR))
    return ScriptDirectory.from_config(cfg).get_current_head()


def current_revision(engine: Engine) -> str | None:
    with engine.connect() as conn:
        return MigrationContext.configure(conn).get_current_revision()


def require_current(engine: Engine) -> None:
    """Refuse to run on a schema this version was not built for (``external`` migrations)."""
    from sqlalchemy.exc import ProgrammingError  # noqa: PLC0415

    from axiom_api.errors import sqlstate  # noqa: PLC0415

    try:
        current = current_revision(engine)
    except ProgrammingError as exc:
        if sqlstate(exc) != "42501":  # insufficient_privilege
            raise
        raise SchemaNotCurrentError(
            "The database role may not read the schema revision: it has not been granted its "
            "privileges yet. Run axiom-migrate as the owner with AXIOM_DATABASE_APP_ROLE and "
            "AXIOM_DATABASE_WORKER_ROLE set (docs/deployment/postgresql.md)."
        ) from None
    head = head_revision()
    if current != head:
        raise SchemaNotCurrentError(
            f"The metadata schema is at revision {current or 'none'}; this version of Axiom "
            f"needs {head}. Run axiom-migrate with the owner role first "
            "(docs/deployment/postgresql.md)."
        )


def grant_roles(engine: Engine, settings: Settings) -> dict[str, int]:
    """Apply the app and worker roles' privileges (PostgreSQL, roles configured)."""
    if not is_postgres(engine) or not (settings.database_app_role or settings.database_worker_role):
        return {}
    from axiom_api.persistence.pg_roles import apply_grants  # noqa: PLC0415

    with engine.begin() as conn:
        return apply_grants(
            conn, app_role=settings.database_app_role, worker_role=settings.database_worker_role
        )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="axiom-migrate", description=__doc__.split("\n")[0])
    parser.add_argument(
        "--check", action="store_true", help="only report whether the schema is current"
    )
    args = parser.parse_args(argv)
    settings = Settings.from_env()
    engine = migration_engine_for(settings)
    try:
        if args.check:
            current, head = current_revision(engine), head_revision()
            print(f"metadata schema at revision {current or 'none'}; this version needs {head}")
            return 0 if current == head else 1
        if is_postgres(engine):
            from axiom_api.persistence.pg_roles import check_role  # noqa: PLC0415

            check_role(engine, separated=False)  # the owner role: no superuser or admin roles
        before = current_revision(engine)
        upgrade(engine)
        granted = grant_roles(engine, settings)
        ensure_service_token(settings)  # provisioned before API/BFF start (no first-run race)
        after = current_revision(engine)
        if after != before:  # ADR-029: a schema change is an administrative event
            from axiom_api.auth.audit import cli_event, record  # noqa: PLC0415
            from axiom_api.persistence.db import make_session_factory  # noqa: PLC0415

            record(
                make_session_factory(engine),
                cli_event("migrate", target={"from": before or "none", "to": after or "none"}),
            )
        print(f"metadata schema at revision {after}")
        for role, tables in granted.items():
            print(f"privileges granted to {role} on {tables} table(s)")
        return 0
    finally:
        engine.dispose()


if __name__ == "__main__":
    sys.exit(main())
