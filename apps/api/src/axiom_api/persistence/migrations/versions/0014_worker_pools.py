"""P8.3: worker pools (projects and jobs carry a pool) and an index for scoped blob reads.

Revision ID: 0014_worker_pools
Revises: 0013_job_queue_seq
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0014_worker_pools"
down_revision = "0013_job_queue_seq"
branch_labels = None
depends_on = None


def upgrade() -> None:
    pool = sa.Column("worker_pool", sa.String(64), nullable=False, server_default="default")
    with op.batch_alter_table("projects") as batch:
        batch.add_column(pool)
    with op.batch_alter_table("jobs") as batch:
        batch.add_column(sa.Column("pool", sa.String(64), nullable=False, server_default="default"))
        batch.create_index("ix_jobs_pool_state", ["pool", "state"])
    with op.batch_alter_table("artifacts") as batch:
        batch.create_index("ix_artifacts_locator", ["locator"])


def downgrade() -> None:
    with op.batch_alter_table("artifacts") as batch:
        batch.drop_index("ix_artifacts_locator")
    with op.batch_alter_table("jobs") as batch:
        batch.drop_index("ix_jobs_pool_state")
        batch.drop_column("pool")
    with op.batch_alter_table("projects") as batch:
        batch.drop_column("worker_pool")
