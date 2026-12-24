"""P8.2: an explicit job queue order that works on PostgreSQL (SQLite used its rowid).

Revision ID: 0013_job_queue_seq
Revises: 0012_users_rbac
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0013_job_queue_seq"
down_revision = "0012_users_rbac"
branch_labels = None
depends_on = None


def upgrade() -> None:
    with op.batch_alter_table("jobs") as batch:
        batch.add_column(sa.Column("queue_seq", sa.Integer, nullable=True))
    if op.get_bind().dialect.name == "sqlite":
        op.execute("UPDATE jobs SET queue_seq = rowid")  # the order the queue used so far
    else:
        op.execute(
            "UPDATE jobs SET queue_seq = o.n FROM (SELECT id, row_number() OVER "
            "(ORDER BY created_at, id) AS n FROM jobs) AS o WHERE jobs.id = o.id"
        )
    with op.batch_alter_table("jobs") as batch:
        batch.alter_column("queue_seq", existing_type=sa.Integer, nullable=False)
        batch.create_index("ix_jobs_queue_seq", ["queue_seq"], unique=True)


def downgrade() -> None:
    with op.batch_alter_table("jobs") as batch:
        batch.drop_index("ix_jobs_queue_seq")
        batch.drop_column("queue_seq")
