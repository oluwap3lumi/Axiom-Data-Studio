"""Programmatic Alembic migrations (no alembic.ini needed; works from any CWD)."""

from __future__ import annotations

from pathlib import Path

from alembic import command
from alembic.config import Config
from alembic.runtime.migration import MigrationContext
from alembic.script import ScriptDirectory
from sqlalchemy import Engine

from axiom_api.persistence.db import make_engine
from axiom_api.security import ensure_service_token
from axiom_api.settings import Settings

MIGRATIONS_DIR = Path(__file__).parent / "migrations"


def _config(engine: Engine) -> Config:
    cfg = Config()
    cfg.set_main_option("script_location", str(MIGRATIONS_DIR))
    cfg.attributes["engine"] = engine
    return cfg


def upgrade(engine: Engine) -> None:
    command.upgrade(_config(engine), "head")


def head_revision() -> str | None:
    cfg = Config()
    cfg.set_main_option("script_location", str(MIGRATIONS_DIR))
    return ScriptDirectory.from_config(cfg).get_current_head()


def current_revision(engine: Engine) -> str | None:
    with engine.connect() as conn:
        return MigrationContext.configure(conn).get_current_revision()


def main() -> None:
    settings = Settings.from_env()
    engine = make_engine(settings.database_path)
    upgrade(engine)
    ensure_service_token(settings)  # provisioned before API/BFF start (no first-run race)
    print(f"metadata schema at revision {current_revision(engine)}")


if __name__ == "__main__":
    main()
