"""Alembic environment: uses the Engine passed in via ``config.attributes``."""

from __future__ import annotations

from alembic import context
from sqlalchemy import Engine

from axiom_api.persistence.models import Base

engine = context.config.attributes.get("engine")
if not isinstance(engine, Engine):
    raise RuntimeError("Run migrations through axiom_api.persistence.migrate")

with engine.connect() as connection:
    context.configure(
        connection=connection,
        target_metadata=Base.metadata,
        render_as_batch=True,
        transaction_per_migration=True,
    )
    with context.begin_transaction():
        context.run_migrations()
    connection.commit()
