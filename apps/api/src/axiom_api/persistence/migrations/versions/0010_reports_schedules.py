"""P7.2: reports (definitions and immutable renders) and schedules (with occurrences).

Revision ID: 0010_reports_schedules
Revises: 0009_decisions
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0010_reports_schedules"
down_revision = "0009_decisions"
branch_labels = None
depends_on = None


def _fk(name: str, target: str, *, nullable: bool = False) -> sa.Column:  # type: ignore[type-arg]
    return sa.Column(name, sa.String(36), sa.ForeignKey(target), nullable=nullable)


def upgrade() -> None:
    op.create_table(
        "reports",
        sa.Column("id", sa.String(36), primary_key=True),
        _fk("project_id", "projects.id"),
        sa.Column("title", sa.String(200), nullable=False),
        sa.Column("definition", sa.JSON, nullable=False),
        sa.Column("created_at", sa.DateTime, nullable=False),
        sa.Column("updated_at", sa.DateTime, nullable=False),
    )
    op.create_index("ix_reports_project", "reports", ["project_id"])
    op.create_table(
        "report_renders",
        sa.Column("id", sa.String(36), primary_key=True),
        _fk("report_id", "reports.id"),
        _fk("run_id", "runs.id", nullable=True),
        sa.Column("definition", sa.JSON, nullable=False),
        sa.Column("content_sha256", sa.String(80), nullable=False),
        sa.Column("claims", sa.Integer, nullable=False),
        sa.Column("evidence", sa.Integer, nullable=False),
        _fk("json_artifact_id", "artifacts.id"),
        _fk("html_artifact_id", "artifacts.id"),
        _fk("csv_artifact_id", "artifacts.id"),
        sa.Column("created_at", sa.DateTime, nullable=False),
    )
    op.create_index("ix_report_renders_report", "report_renders", ["report_id", "created_at"])
    op.create_table(
        "schedules",
        sa.Column("id", sa.String(36), primary_key=True),
        _fk("project_id", "projects.id"),
        sa.Column("name", sa.String(120), nullable=False),
        sa.Column("target_kind", sa.String(24), nullable=False),
        sa.Column("target_id", sa.String(36), nullable=False),
        sa.Column("trigger", sa.JSON, nullable=False),
        sa.Column("timezone", sa.String(64), nullable=False),
        sa.Column("missed_policy", sa.String(16), nullable=False),
        sa.Column("enabled", sa.Boolean, nullable=False),
        sa.Column("next_run_at", sa.DateTime),
        sa.Column("checked_until", sa.DateTime, nullable=False),
        sa.Column("last_tick_at", sa.DateTime),
        sa.Column("created_at", sa.DateTime, nullable=False),
    )
    op.create_index("ix_schedules_due", "schedules", ["enabled", "next_run_at"])
    op.create_table(
        "schedule_occurrences",
        sa.Column("id", sa.String(36), primary_key=True),
        _fk("schedule_id", "schedules.id"),
        sa.Column("occurrence_key", sa.String(40), nullable=False),
        sa.Column("scheduled_for", sa.DateTime, nullable=False),
        sa.Column("status", sa.String(24), nullable=False),
        _fk("job_id", "jobs.id", nullable=True),
        sa.Column("note", sa.Text, nullable=False),
        sa.Column("created_at", sa.DateTime, nullable=False),
        sa.UniqueConstraint("schedule_id", "occurrence_key", name="uq_schedule_occurrence"),
    )
    op.create_index(
        "ix_schedule_occurrences_schedule", "schedule_occurrences", ["schedule_id", "scheduled_for"]
    )


def downgrade() -> None:
    for name in ("schedule_occurrences", "schedules", "report_renders", "reports"):
        op.drop_table(name)
