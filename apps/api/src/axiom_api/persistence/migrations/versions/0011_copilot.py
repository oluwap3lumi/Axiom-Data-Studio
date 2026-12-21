"""P7.3: optional AI copilot (conversations, messages exactly as sent, approvals).

Revision ID: 0011_copilot
Revises: 0010_reports_schedules
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0011_copilot"
down_revision = "0010_reports_schedules"
branch_labels = None
depends_on = None


def _fk(name: str, target: str) -> sa.Column:  # type: ignore[type-arg]
    return sa.Column(name, sa.String(36), sa.ForeignKey(target), nullable=False)


def upgrade() -> None:
    op.create_table(
        "copilot_conversations",
        sa.Column("id", sa.String(36), primary_key=True),
        _fk("project_id", "projects.id"),
        sa.Column("provider", sa.String(32), nullable=False),
        sa.Column("model", sa.String(120), nullable=False),
        sa.Column("destination", sa.String(253), nullable=False),
        sa.Column("share_results", sa.Boolean, nullable=False),
        sa.Column("tokens_in", sa.Integer, nullable=False),
        sa.Column("tokens_out", sa.Integer, nullable=False),
        sa.Column("claim_seq", sa.Integer, nullable=False),
        sa.Column("busy_since", sa.DateTime),
        sa.Column("created_at", sa.DateTime, nullable=False),
        sa.Column("updated_at", sa.DateTime, nullable=False),
    )
    op.create_index(
        "ix_copilot_conversations_project", "copilot_conversations", ["project_id", "created_at"]
    )
    op.create_table(
        "copilot_messages",
        sa.Column("id", sa.String(36), primary_key=True),
        _fk("conversation_id", "copilot_conversations.id"),
        sa.Column("seq", sa.Integer, nullable=False),
        sa.Column("kind", sa.String(16), nullable=False),
        sa.Column("content", sa.JSON, nullable=False),
        sa.Column("given", sa.JSON, nullable=False),
        sa.Column("created_at", sa.DateTime, nullable=False),
        sa.UniqueConstraint("conversation_id", "seq", name="uq_copilot_message_seq"),
    )
    op.create_table(
        "copilot_actions",
        sa.Column("id", sa.String(36), primary_key=True),
        _fk("conversation_id", "copilot_conversations.id"),
        sa.Column("tool", sa.String(64), nullable=False),
        sa.Column("kind", sa.String(16), nullable=False),
        sa.Column("summary", sa.Text, nullable=False),
        sa.Column("args", sa.JSON, nullable=False),
        sa.Column("payload", sa.JSON),
        sa.Column("status", sa.String(16), nullable=False),
        sa.Column("result", sa.JSON),
        sa.Column("delivered", sa.Boolean, nullable=False),
        sa.Column("created_at", sa.DateTime, nullable=False),
        sa.Column("decided_at", sa.DateTime),
    )
    op.create_index(
        "ix_copilot_actions_conversation", "copilot_actions", ["conversation_id", "created_at"]
    )


def downgrade() -> None:
    for name in ("copilot_actions", "copilot_messages", "copilot_conversations"):
        op.drop_table(name)
