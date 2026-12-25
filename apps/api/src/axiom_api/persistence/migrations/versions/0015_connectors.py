"""P8.4: encrypted connector secrets, connections and dataset sources.

Revision ID: 0015_connectors
Revises: 0014_worker_pools
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0015_connectors"
down_revision = "0014_worker_pools"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "connector_secrets",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("project_id", sa.String(36), sa.ForeignKey("projects.id"), nullable=False),
        sa.Column("name", sa.String(120), nullable=False),
        sa.Column("name_key", sa.String(120), nullable=False),
        sa.Column("ciphertext", sa.LargeBinary, nullable=False),
        sa.Column("key_id", sa.String(16), nullable=False),
        sa.Column("created_by", sa.String(36)),
        sa.Column("created_at", sa.DateTime, nullable=False),
        sa.Column("updated_at", sa.DateTime, nullable=False),
        sa.UniqueConstraint("project_id", "name_key"),
    )
    op.create_index("ix_connector_secrets_project_id", "connector_secrets", ["project_id"])
    op.create_table(
        "connections",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("project_id", sa.String(36), sa.ForeignKey("projects.id"), nullable=False),
        sa.Column("name", sa.String(120), nullable=False),
        sa.Column("name_key", sa.String(120), nullable=False),
        sa.Column("kind", sa.String(16), nullable=False),
        sa.Column("config", sa.JSON, nullable=False),
        sa.Column("secret_id", sa.String(36), sa.ForeignKey("connector_secrets.id")),
        sa.Column("created_at", sa.DateTime, nullable=False),
        sa.Column("updated_at", sa.DateTime, nullable=False),
        sa.Column("health_status", sa.String(16), nullable=False),
        sa.Column("health_checked_at", sa.DateTime),
        sa.Column("health_detail", sa.JSON, nullable=False),
        sa.UniqueConstraint("project_id", "name_key"),
    )
    op.create_index("ix_connections_project_id", "connections", ["project_id"])
    op.create_table(
        "dataset_sources",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("project_id", sa.String(36), sa.ForeignKey("projects.id"), nullable=False),
        sa.Column("connection_id", sa.String(36), sa.ForeignKey("connections.id"), nullable=False),
        sa.Column("dataset_name", sa.String(120), nullable=False),
        sa.Column("dataset_id", sa.String(36), sa.ForeignKey("datasets.id"), unique=True),
        sa.Column("source", sa.JSON, nullable=False),
        sa.Column("load", sa.JSON, nullable=False),
        sa.Column("last_version_id", sa.String(36), sa.ForeignKey("dataset_versions.id")),
        sa.Column("watermark", sa.JSON),
        sa.Column("last_load_at", sa.DateTime),
        sa.Column("created_at", sa.DateTime, nullable=False),
    )
    op.create_index("ix_dataset_sources_project_id", "dataset_sources", ["project_id"])
    op.create_index("ix_dataset_sources_connection_id", "dataset_sources", ["connection_id"])


def downgrade() -> None:
    op.drop_table("dataset_sources")
    op.drop_table("connections")
    op.drop_table("connector_secrets")
