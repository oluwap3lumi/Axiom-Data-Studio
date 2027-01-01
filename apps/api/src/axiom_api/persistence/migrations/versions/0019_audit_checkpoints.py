"""ADR-029: signed audit checkpoints and append-only audit tables.

Revision ID: 0019_audit_checkpoints
Revises: 0018_observability

Adds one table and database triggers; nothing is rewritten or removed:

* ``audit_checkpoints``: signed statements of the audit chain's head
  (``axiom-admin audit-checkpoint``).
* Triggers that refuse UPDATE and DELETE on ``audit_events`` and ``audit_checkpoints`` (and
  TRUNCATE on PostgreSQL), whoever runs them. The one exception is ``axiom-admin
  audit-purge``. On PostgreSQL it sets ``axiom.audit_purge`` for its own transaction and
  may then delete old events. On SQLite it drops and re-creates the event trigger inside
  its transaction.

The triggers stop mistakes and any role that was given more privileges than it should
have. They do not stop the table owner or a superuser, who can disable them. Signed
checkpoints stored outside the database cover that case.
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0019_audit_checkpoints"
down_revision = "0018_observability"
branch_labels = None
depends_on = None

TABLES = ("audit_events", "audit_checkpoints")

PG_FUNCTION = """
CREATE FUNCTION axiom_audit_append_only() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF TG_OP = 'DELETE' AND TG_TABLE_NAME = 'audit_events'
       AND current_setting('axiom.audit_purge', true) = 'on' THEN
        RETURN OLD;
    END IF;
    RAISE EXCEPTION 'audit records are append-only (% on %)', TG_OP, TG_TABLE_NAME;
END
$$
"""

# SQLite has no session settings: audit-purge drops audit_events_no_delete for the length
# of its transaction and creates it again (SQLITE_TRIGGERS below is the definition it uses).
SQLITE_TRIGGERS = {
    f"{table}_no_{op_name.lower()}": (
        f"CREATE TRIGGER {table}_no_{op_name.lower()} BEFORE {op_name} ON {table} "
        f"BEGIN SELECT RAISE(ABORT, 'audit records are append-only ({op_name} on {table})'); "
        "END"
    )
    for table in TABLES
    for op_name in ("UPDATE", "DELETE")
}


def upgrade() -> None:
    op.create_table(
        "audit_checkpoints",
        sa.Column("seq", sa.Integer, primary_key=True, autoincrement=False),
        sa.Column("at", sa.DateTime, nullable=False),
        sa.Column("event_seq", sa.Integer, nullable=False),
        sa.Column("event_hash", sa.String(64), nullable=False),
        sa.Column("envelope", sa.JSON, nullable=False),
    )
    if op.get_bind().dialect.name == "postgresql":
        op.execute(PG_FUNCTION)
        for table in TABLES:
            op.execute(
                f"CREATE TRIGGER {table}_append_only BEFORE UPDATE OR DELETE ON {table} "
                "FOR EACH ROW EXECUTE FUNCTION axiom_audit_append_only()"
            )
            op.execute(
                f"CREATE TRIGGER {table}_no_truncate BEFORE TRUNCATE ON {table} "
                "FOR EACH STATEMENT EXECUTE FUNCTION axiom_audit_append_only()"
            )
    else:
        for statement in SQLITE_TRIGGERS.values():
            op.execute(statement)


def downgrade() -> None:
    if op.get_bind().dialect.name == "postgresql":
        for table in TABLES:
            op.execute(f"DROP TRIGGER IF EXISTS {table}_append_only ON {table}")
            op.execute(f"DROP TRIGGER IF EXISTS {table}_no_truncate ON {table}")
        op.execute("DROP FUNCTION IF EXISTS axiom_audit_append_only()")
    else:
        for name in SQLITE_TRIGGERS:
            op.execute(f"DROP TRIGGER IF EXISTS {name}")
    op.drop_table("audit_checkpoints")
