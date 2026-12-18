"""P6: decision models (immutable revisions), decision runs and decision briefs.

Revision ID: 0009_decisions
Revises: 0008_qualitative
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0009_decisions"
down_revision = "0008_qualitative"
branch_labels = None
depends_on = None


def _fk(name: str, target: str, *, nullable: bool = False) -> sa.Column:  # type: ignore[type-arg]
    return sa.Column(name, sa.String(36), sa.ForeignKey(target), nullable=nullable)


def upgrade() -> None:
    op.create_table(
        "decision_models",
        sa.Column("id", sa.String(36), primary_key=True),
        _fk("project_id", "projects.id"),
        sa.Column("name", sa.String(120), nullable=False),
        sa.Column("name_key", sa.String(120), nullable=False),
        sa.Column("current_revision", sa.Integer, nullable=False),
        sa.Column("created_at", sa.DateTime, nullable=False),
        sa.UniqueConstraint("project_id", "name_key"),
    )
    op.create_index("ix_decision_models_project", "decision_models", ["project_id"])
    op.create_table(
        "decision_model_revisions",
        sa.Column("id", sa.String(36), primary_key=True),
        _fk("model_id", "decision_models.id"),
        sa.Column("number", sa.Integer, nullable=False),
        sa.Column("spec", sa.JSON, nullable=False),
        sa.Column("sha256", sa.String(80), nullable=False),
        sa.Column("source", sa.JSON, nullable=False),
        sa.Column("note", sa.Text, nullable=False),
        sa.Column("created_at", sa.DateTime, nullable=False),
        sa.UniqueConstraint("model_id", "number"),
    )
    op.create_index("ix_decision_model_revisions_model", "decision_model_revisions", ["model_id"])
    op.create_table(
        "decision_runs",
        sa.Column("id", sa.String(36), primary_key=True),
        _fk("project_id", "projects.id"),
        _fk("model_id", "decision_models.id"),
        _fk("revision_id", "decision_model_revisions.id"),
        _fk("run_id", "runs.id"),
        sa.Column("kind", sa.String(16), nullable=False),
        sa.Column("label", sa.String(120), nullable=False),
        sa.Column("status", sa.String(24), nullable=False),
        sa.Column("summary", sa.JSON, nullable=False),
        _fk("artifact_id", "artifacts.id"),
        sa.Column("created_at", sa.DateTime, nullable=False),
    )
    op.create_index("ix_decision_runs_model", "decision_runs", ["model_id", "created_at"])
    op.create_table(
        "decision_briefs",
        sa.Column("id", sa.String(36), primary_key=True),
        _fk("project_id", "projects.id"),
        _fk("model_id", "decision_models.id"),
        sa.Column("title", sa.String(200), nullable=False),
        sa.Column("status", sa.String(16), nullable=False),
        sa.Column("content", sa.JSON, nullable=False),
        sa.Column("content_sha256", sa.String(80), nullable=False),
        sa.Column("decided_by", sa.String(80)),
        sa.Column("decided_at", sa.DateTime),
        sa.Column("decision_note", sa.Text),
        _fk("supersedes_id", "decision_briefs.id", nullable=True),
        sa.Column("created_at", sa.DateTime, nullable=False),
    )
    op.create_index("ix_decision_briefs_project", "decision_briefs", ["project_id", "created_at"])


def downgrade() -> None:
    for name in ("decision_briefs", "decision_runs", "decision_model_revisions", "decision_models"):
        op.drop_table(name)
