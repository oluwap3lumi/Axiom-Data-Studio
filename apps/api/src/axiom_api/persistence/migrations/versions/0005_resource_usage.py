"""Pre-P3 hardening: record per-run resource usage.

Revision ID: 0005_resource_usage
Revises: 0004_workflows
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0005_resource_usage"
down_revision = "0004_workflows"
branch_labels = None
depends_on = None


def upgrade() -> None:
    with op.batch_alter_table("runs") as batch:
        batch.add_column(sa.Column("resource_usage", sa.JSON, nullable=True))


def downgrade() -> None:
    with op.batch_alter_table("runs") as batch:
        batch.drop_column("resource_usage")
