"""P3: statistical analysis results (method registry runs).

Revision ID: 0006_analysis_results
Revises: 0005_resource_usage
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0006_analysis_results"
down_revision = "0005_resource_usage"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "analysis_results",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("project_id", sa.String(36), sa.ForeignKey("projects.id"), nullable=False),
        sa.Column(
            "dataset_version_id",
            sa.String(36),
            sa.ForeignKey("dataset_versions.id"),
            nullable=False,
        ),
        sa.Column("run_id", sa.String(36), sa.ForeignKey("runs.id"), nullable=False),
        sa.Column("method_id", sa.String(64), nullable=False),
        sa.Column("method_version", sa.Integer, nullable=False),
        sa.Column("config", sa.JSON, nullable=False),
        sa.Column("status", sa.String(32), nullable=False),
        sa.Column("title", sa.String(200), nullable=False),
        sa.Column("n_rows", sa.Integer, nullable=False),
        sa.Column("n_used", sa.Integer, nullable=False),
        sa.Column("artifact_id", sa.String(36), sa.ForeignKey("artifacts.id"), nullable=False),
        sa.Column("created_at", sa.DateTime, nullable=False),
    )
    op.create_index("ix_analysis_results_project", "analysis_results", ["project_id", "created_at"])
    op.create_index("ix_analysis_results_version", "analysis_results", ["dataset_version_id"])


def downgrade() -> None:
    op.drop_index("ix_analysis_results_version", "analysis_results")
    op.drop_index("ix_analysis_results_project", "analysis_results")
    op.drop_table("analysis_results")
