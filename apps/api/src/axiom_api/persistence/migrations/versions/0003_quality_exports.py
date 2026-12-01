"""P1: quality reports; CSV/HTML export artifacts on profile reports.

Revision ID: 0003_quality_exports
Revises: 0002_datasets
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0003_quality_exports"
down_revision = "0002_datasets"
branch_labels = None
depends_on = None


def upgrade() -> None:
    with op.batch_alter_table("profile_reports") as batch:
        batch.add_column(sa.Column("csv_artifact_id", sa.String(36), nullable=True))
        batch.add_column(sa.Column("html_artifact_id", sa.String(36), nullable=True))
        batch.create_foreign_key(
            "fk_profile_csv_artifact", "artifacts", ["csv_artifact_id"], ["id"]
        )
        batch.create_foreign_key(
            "fk_profile_html_artifact", "artifacts", ["html_artifact_id"], ["id"]
        )
    op.create_table(
        "quality_reports",
        sa.Column("id", sa.String(36), primary_key=True),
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
        sa.Column("artifact_id", sa.String(36), sa.ForeignKey("artifacts.id"), nullable=False),
        sa.Column("csv_artifact_id", sa.String(36), sa.ForeignKey("artifacts.id"), nullable=False),
        sa.Column("passed", sa.Integer, nullable=False),
        sa.Column("failed", sa.Integer, nullable=False),
        sa.Column("not_evaluated", sa.Integer, nullable=False),
        sa.Column("created_at", sa.DateTime, nullable=False),
    )
    op.create_index(
        "ix_quality_reports_dataset_version_id", "quality_reports", ["dataset_version_id"]
    )


def downgrade() -> None:
    op.drop_table("quality_reports")
    with op.batch_alter_table("profile_reports") as batch:
        batch.drop_constraint("fk_profile_html_artifact", type_="foreignkey")
        batch.drop_constraint("fk_profile_csv_artifact", type_="foreignkey")
        batch.drop_column("html_artifact_id")
        batch.drop_column("csv_artifact_id")
