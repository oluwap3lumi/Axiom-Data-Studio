"""P8.5: Ed25519 signatures of artifacts (report renders).

Revision ID: 0016_artifact_signatures
Revises: 0015_connectors
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0016_artifact_signatures"
down_revision = "0015_connectors"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "artifact_signatures",
        sa.Column("artifact_id", sa.String(36), sa.ForeignKey("artifacts.id"), primary_key=True),
        sa.Column("project_id", sa.String(36), sa.ForeignKey("projects.id"), nullable=False),
        sa.Column("key_id", sa.String(16), nullable=False),
        sa.Column("envelope", sa.JSON, nullable=False),
        sa.Column("created_at", sa.DateTime, nullable=False),
    )
    op.create_index("ix_artifact_signatures_project_id", "artifact_signatures", ["project_id"])
    op.create_index("ix_artifact_signatures_key_id", "artifact_signatures", ["key_id"])


def downgrade() -> None:
    op.drop_index("ix_artifact_signatures_key_id", "artifact_signatures")
    op.drop_index("ix_artifact_signatures_project_id", "artifact_signatures")
    op.drop_table("artifact_signatures")
