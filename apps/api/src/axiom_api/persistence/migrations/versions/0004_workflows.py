"""P2: workflows, immutable revisions, node runs, lineage, node cache.

Revision ID: 0004_workflows
Revises: 0003_quality_exports
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0004_workflows"
down_revision = "0003_quality_exports"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # Circular reference with workflow_revisions: see 0002_datasets (P8.2, PostgreSQL).
    sqlite = op.get_bind().dialect.name == "sqlite"
    latest_fk = (
        [sa.ForeignKey("workflow_revisions.id", name="fk_workflows_latest_revision")]
        if sqlite
        else []
    )
    op.create_table(
        "workflows",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("project_id", sa.String(36), sa.ForeignKey("projects.id"), nullable=False),
        sa.Column("name", sa.String(120), nullable=False),
        sa.Column("name_key", sa.String(120), nullable=False),
        sa.Column("description", sa.Text),
        sa.Column("draft_json", sa.JSON, nullable=False),
        sa.Column("latest_revision_id", sa.String(36), *latest_fk),
        sa.Column("created_at", sa.DateTime, nullable=False),
        sa.Column("updated_at", sa.DateTime, nullable=False),
        sa.Column("archived_at", sa.DateTime),
        sa.UniqueConstraint("project_id", "name_key"),
    )
    op.create_index("ix_workflows_project_id", "workflows", ["project_id"])
    op.create_table(
        "workflow_revisions",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("workflow_id", sa.String(36), sa.ForeignKey("workflows.id"), nullable=False),
        sa.Column("version_number", sa.Integer, nullable=False),
        sa.Column("graph_json", sa.JSON, nullable=False),
        sa.Column("graph_digest", sa.String(80), nullable=False),
        sa.Column("layout_json", sa.JSON, nullable=False),
        sa.Column("created_at", sa.DateTime, nullable=False),
        sa.UniqueConstraint("workflow_id", "version_number"),
    )
    op.create_index("ix_workflow_revisions_workflow_id", "workflow_revisions", ["workflow_id"])
    if not sqlite:
        op.create_foreign_key(
            "fk_workflows_latest_revision",
            "workflows",
            "workflow_revisions",
            ["latest_revision_id"],
            ["id"],
        )
    with op.batch_alter_table("runs") as batch:
        batch.add_column(sa.Column("revision_id", sa.String(36), nullable=True))
        batch.create_foreign_key("fk_runs_revision", "workflow_revisions", ["revision_id"], ["id"])
    op.create_table(
        "node_runs",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("run_id", sa.String(36), sa.ForeignKey("runs.id"), nullable=False),
        sa.Column("node_id", sa.String(64), nullable=False),
        sa.Column("node_type", sa.String(64), nullable=False),
        sa.Column("node_version", sa.Integer, nullable=False),
        sa.Column("status", sa.String(16), nullable=False),
        sa.Column("position", sa.Integer, nullable=False),
        sa.Column("resolved_config", sa.JSON, nullable=False),
        sa.Column("cache_key", sa.String(80)),
        sa.Column("cache_hit", sa.Boolean, nullable=False),
        sa.Column("inputs", sa.JSON, nullable=False),
        sa.Column("outputs", sa.JSON, nullable=False),
        sa.Column("rows_in", sa.JSON, nullable=False),
        sa.Column("rows_out", sa.Integer),
        sa.Column("diagnostics", sa.JSON, nullable=False),
        sa.Column("warnings", sa.JSON, nullable=False),
        sa.Column("duration_ms", sa.Integer),
        sa.Column("error_code", sa.String(64)),
        sa.Column("error_message", sa.Text),
        sa.Column("error_details", sa.JSON, nullable=False),
        sa.Column("created_at", sa.DateTime, nullable=False),
        sa.Column("finished_at", sa.DateTime),
        sa.UniqueConstraint("run_id", "node_id"),
    )
    op.create_index("ix_node_runs_run_id", "node_runs", ["run_id"])
    op.create_table(
        "lineage_edges",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("run_id", sa.String(36), sa.ForeignKey("runs.id"), nullable=False),
        sa.Column("node_run_id", sa.String(36), sa.ForeignKey("node_runs.id"), nullable=False),
        sa.Column(
            "input_artifact_id", sa.String(36), sa.ForeignKey("artifacts.id"), nullable=False
        ),
        sa.Column(
            "output_artifact_id", sa.String(36), sa.ForeignKey("artifacts.id"), nullable=False
        ),
        sa.Column("relation", sa.String(64), nullable=False),
    )
    op.create_index("ix_lineage_input", "lineage_edges", ["input_artifact_id"])
    op.create_index("ix_lineage_output", "lineage_edges", ["output_artifact_id"])
    op.create_table(
        "node_cache",
        sa.Column("cache_key", sa.String(80), nullable=False),
        sa.Column("project_id", sa.String(36), sa.ForeignKey("projects.id"), nullable=False),
        sa.Column("outputs", sa.JSON, nullable=False),
        sa.Column("run_id", sa.String(36), sa.ForeignKey("runs.id"), nullable=False),
        sa.Column("created_at", sa.DateTime, nullable=False),
        sa.PrimaryKeyConstraint("project_id", "cache_key"),
    )


def downgrade() -> None:
    if op.get_bind().dialect.name != "sqlite":
        op.drop_constraint("fk_workflows_latest_revision", "workflows", type_="foreignkey")
    op.drop_table("node_cache")
    op.drop_table("lineage_edges")
    op.drop_table("node_runs")
    with op.batch_alter_table("runs") as batch:
        batch.drop_constraint("fk_runs_revision", type_="foreignkey")
        batch.drop_column("revision_id")
    op.drop_table("workflow_revisions")
    op.drop_table("workflows")
