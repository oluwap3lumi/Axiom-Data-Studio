"""P1: artifacts, uploads, datasets, dataset versions, profile reports.

Revision ID: 0002_datasets
Revises: 0001_core
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0002_datasets"
down_revision = "0001_core"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # datasets.latest_version_id and dataset_versions.dataset_id reference each other. SQLite
    # accepts the forward reference in CREATE TABLE (unchanged here for existing workspaces);
    # other databases get the constraint once both tables exist (P8.2, PostgreSQL).
    sqlite = op.get_bind().dialect.name == "sqlite"
    latest_fk = (
        [sa.ForeignKey("dataset_versions.id", name="fk_datasets_latest_version")] if sqlite else []
    )
    op.create_table(
        "artifacts",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("project_id", sa.String(36), sa.ForeignKey("projects.id"), nullable=False),
        sa.Column("kind", sa.String(64), nullable=False),
        sa.Column("media_type", sa.String(128), nullable=False),
        sa.Column("digest", sa.String(80), nullable=False),
        sa.Column("locator", sa.String(256), nullable=False),
        sa.Column("byte_size", sa.Integer, nullable=False),
        sa.Column("schema_version", sa.Integer, nullable=False),
        sa.Column("produced_by_run_id", sa.String(36), sa.ForeignKey("runs.id")),
        sa.Column("created_at", sa.DateTime, nullable=False),
    )
    op.create_index("ix_artifacts_project_id", "artifacts", ["project_id"])
    op.create_index("ix_artifacts_digest", "artifacts", ["digest"])
    op.create_table(
        "uploads",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("project_id", sa.String(36), sa.ForeignKey("projects.id"), nullable=False),
        sa.Column("artifact_id", sa.String(36), sa.ForeignKey("artifacts.id"), nullable=False),
        sa.Column("display_name", sa.String(255), nullable=False),
        sa.Column("source_format", sa.String(16), nullable=False),
        sa.Column("created_at", sa.DateTime, nullable=False),
    )
    op.create_index("ix_uploads_project_id", "uploads", ["project_id"])
    op.create_table(
        "datasets",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("project_id", sa.String(36), sa.ForeignKey("projects.id"), nullable=False),
        sa.Column("name", sa.String(120), nullable=False),
        sa.Column("name_key", sa.String(120), nullable=False),
        sa.Column("latest_version_id", sa.String(36), *latest_fk),
        sa.Column("created_at", sa.DateTime, nullable=False),
        sa.Column("archived_at", sa.DateTime),
        sa.UniqueConstraint("project_id", "name_key"),
    )
    op.create_index("ix_datasets_project_id", "datasets", ["project_id"])
    op.create_table(
        "dataset_versions",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("dataset_id", sa.String(36), sa.ForeignKey("datasets.id"), nullable=False),
        sa.Column("version_number", sa.Integer, nullable=False),
        sa.Column("parent_version_id", sa.String(36), sa.ForeignKey("dataset_versions.id")),
        sa.Column("upload_id", sa.String(36), sa.ForeignKey("uploads.id")),
        sa.Column("raw_artifact_id", sa.String(36), sa.ForeignKey("artifacts.id"), nullable=False),
        sa.Column(
            "normalized_artifact_id", sa.String(36), sa.ForeignKey("artifacts.id"), nullable=False
        ),
        sa.Column("rejects_artifact_id", sa.String(36), sa.ForeignKey("artifacts.id")),
        sa.Column("digest", sa.String(80), nullable=False),
        sa.Column("schema_json", sa.JSON, nullable=False),
        sa.Column("row_count", sa.Integer, nullable=False),
        sa.Column("rejected_line_count", sa.Integer, nullable=False),
        sa.Column("source_format", sa.String(16), nullable=False),
        sa.Column("import_options", sa.JSON, nullable=False),
        sa.Column("warnings", sa.JSON, nullable=False),
        sa.Column("import_run_id", sa.String(36), sa.ForeignKey("runs.id"), nullable=False),
        sa.Column("created_at", sa.DateTime, nullable=False),
        sa.UniqueConstraint("dataset_id", "version_number"),
    )
    op.create_index("ix_dataset_versions_dataset_id", "dataset_versions", ["dataset_id"])
    if not sqlite:
        op.create_foreign_key(
            "fk_datasets_latest_version",
            "datasets",
            "dataset_versions",
            ["latest_version_id"],
            ["id"],
        )
    op.create_table(
        "profile_reports",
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
        sa.Column("exact", sa.Boolean, nullable=False),
        sa.Column("artifact_id", sa.String(36), sa.ForeignKey("artifacts.id"), nullable=False),
        sa.Column("warnings", sa.JSON, nullable=False),
        sa.Column("created_at", sa.DateTime, nullable=False),
    )
    op.create_index(
        "ix_profile_reports_dataset_version_id", "profile_reports", ["dataset_version_id"]
    )


def downgrade() -> None:
    if op.get_bind().dialect.name != "sqlite":
        op.drop_constraint("fk_datasets_latest_version", "datasets", type_="foreignkey")
    op.drop_table("profile_reports")
    op.drop_table("dataset_versions")
    op.drop_table("datasets")
    op.drop_table("uploads")
    op.drop_table("artifacts")
