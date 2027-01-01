"""ADR-027: runner registrations, maintenance results and job trace ids.

Revision ID: 0018_observability
Revises: 0017_admin_grants

Adds two tables and one nullable column; nothing is rewritten or removed:

* ``runner_instances``: each runner process registers, renews the row while it runs and
  marks it stopped on a clean exit (worker availability and restart detection).
* ``ops_runs``: the outcome of each ``axiom-admin`` backup, backup verification and audit
  verification (backup and audit alerts).
* ``jobs.trace_id``: the trace id of the request that queued a job, so its logs join up.

Two indexes on ``jobs`` keep the scrape-time "last 15 minutes" queries cheap. On
PostgreSQL ``CREATE INDEX`` blocks writes to ``jobs`` while it builds; on a large table run
the migration in a quiet period.
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0018_observability"
down_revision = "0017_admin_grants"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "runner_instances",
        sa.Column("id", sa.String(64), primary_key=True),
        sa.Column("pool", sa.String(64), nullable=False),
        sa.Column("version", sa.String(32), nullable=False),
        sa.Column("slots", sa.Integer, nullable=False),
        sa.Column("busy", sa.Integer, nullable=False),
        sa.Column("started_at", sa.DateTime, nullable=False),
        sa.Column("last_seen_at", sa.DateTime, nullable=False),
        sa.Column("stopped_at", sa.DateTime),
        sa.Column("stats", sa.JSON, nullable=False),
    )
    op.create_index("ix_runner_instances_seen", "runner_instances", ["last_seen_at"])
    op.create_table(
        "ops_runs",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("task", sa.String(32), nullable=False),
        sa.Column("outcome", sa.String(16), nullable=False),
        sa.Column("started_at", sa.DateTime, nullable=False),
        sa.Column("finished_at", sa.DateTime, nullable=False),
        sa.Column("details", sa.JSON, nullable=False),
    )
    op.create_index("ix_ops_runs_task_finished", "ops_runs", ["task", "finished_at"])
    with op.batch_alter_table("jobs") as batch:
        batch.add_column(sa.Column("trace_id", sa.String(32)))
    op.create_index("ix_jobs_finished_at", "jobs", ["finished_at"])
    op.create_index("ix_jobs_started_at", "jobs", ["started_at"])


def downgrade() -> None:
    op.drop_index("ix_jobs_started_at", "jobs")
    op.drop_index("ix_jobs_finished_at", "jobs")
    with op.batch_alter_table("jobs") as batch:
        batch.drop_column("trace_id")
    op.drop_index("ix_ops_runs_task_finished", "ops_runs")
    op.drop_table("ops_runs")
    op.drop_index("ix_runner_instances_seen", "runner_instances")
    op.drop_table("runner_instances")
