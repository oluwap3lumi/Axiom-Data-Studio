"""ADR-022: administrators bound to one identity.

Revision ID: 0017_admin_grants
Revises: 0016_artifact_signatures

No grants are created here. Until now, administrators were derived from AXIOM_ADMIN_EMAILS
on every request. After this migration an administrator needs a grant: with
AXIOM_ADMIN_PROVISIONING=sign_in (the default) it is created at their next sign-in, unless
another account shares the address (then `axiom-admin admin-grant` decides). Nobody gains
rights through the migration itself.
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0017_admin_grants"
down_revision = "0016_artifact_signatures"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "admin_grants",
        sa.Column("user_id", sa.String(36), sa.ForeignKey("users.id"), primary_key=True),
        sa.Column("email", sa.String(320), nullable=False),
        sa.Column("granted_by", sa.String(16), nullable=False),
        sa.Column("granted_at", sa.DateTime, nullable=False),
        sa.Column("revoked_at", sa.DateTime),
    )
    op.create_index("ix_admin_grants_email", "admin_grants", ["email"])


def downgrade() -> None:
    op.drop_index("ix_admin_grants_email", "admin_grants")
    op.drop_table("admin_grants")
