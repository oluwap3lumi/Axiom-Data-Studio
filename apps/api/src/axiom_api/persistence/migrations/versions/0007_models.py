"""P4: model versions (trusted local model bundles) and prediction runs.

Revision ID: 0007_models
Revises: 0006_analysis_results
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0007_models"
down_revision = "0006_analysis_results"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "model_versions",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("project_id", sa.String(36), sa.ForeignKey("projects.id"), nullable=False),
        sa.Column(
            "dataset_version_id",
            sa.String(36),
            sa.ForeignKey("dataset_versions.id"),
            nullable=False,
        ),
        sa.Column("run_id", sa.String(36), sa.ForeignKey("runs.id"), nullable=False),
        sa.Column("name", sa.String(200), nullable=False),
        sa.Column("task", sa.String(32), nullable=False),
        sa.Column("algorithm", sa.String(64), nullable=False),
        sa.Column("engine_version", sa.Integer, nullable=False),
        sa.Column("status", sa.String(32), nullable=False),
        sa.Column("target", sa.String(128)),
        sa.Column("primary_metric", sa.String(64)),
        sa.Column("metrics", sa.JSON, nullable=False),
        sa.Column("feature_schema", sa.JSON, nullable=False),
        sa.Column("config", sa.JSON, nullable=False),
        sa.Column(
            "envelope_artifact_id", sa.String(36), sa.ForeignKey("artifacts.id"), nullable=False
        ),
        sa.Column(
            "model_artifact_id", sa.String(36), sa.ForeignKey("artifacts.id"), nullable=False
        ),
        sa.Column("model_tag", sa.String(64), nullable=False),
        sa.Column(
            "predictions_artifact_id", sa.String(36), sa.ForeignKey("artifacts.id"), nullable=False
        ),
        sa.Column("environment_hash", sa.String(80), nullable=False),
        sa.Column("created_at", sa.DateTime, nullable=False),
    )
    op.create_index("ix_model_versions_project", "model_versions", ["project_id", "created_at"])
    op.create_table(
        "model_predictions",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("project_id", sa.String(36), sa.ForeignKey("projects.id"), nullable=False),
        sa.Column(
            "model_version_id", sa.String(36), sa.ForeignKey("model_versions.id"), nullable=False
        ),
        sa.Column(
            "input_dataset_version_id",
            sa.String(36),
            sa.ForeignKey("dataset_versions.id"),
            nullable=False,
        ),
        sa.Column(
            "output_dataset_version_id",
            sa.String(36),
            sa.ForeignKey("dataset_versions.id"),
            nullable=False,
        ),
        sa.Column("run_id", sa.String(36), sa.ForeignKey("runs.id"), nullable=False),
        sa.Column("report", sa.JSON, nullable=False),
        sa.Column("n_rows", sa.Integer, nullable=False),
        sa.Column("created_at", sa.DateTime, nullable=False),
    )
    op.create_index("ix_model_predictions_model", "model_predictions", ["model_version_id"])


def downgrade() -> None:
    op.drop_index("ix_model_predictions_model", "model_predictions")
    op.drop_table("model_predictions")
    op.drop_index("ix_model_versions_project", "model_versions")
    op.drop_table("model_versions")
