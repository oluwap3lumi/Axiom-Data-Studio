"""PostgreSQL role checks and table privileges (ADR-023).

Three roles (``deploy/postgres/provision.sql`` creates them):

* **owner**: owns the schema and every table; used only by ``axiom-migrate`` and restore.
* **app** (the API): reads and changes rows, never the schema. Audit events can only be
  added and read (the hash chain is also enforced by the database).
* **worker** (the runner and its job processes): the tables job code may touch
  (``axiom_api.persistence.scope``) plus the connector secret it decrypts for a job and the
  artifact signatures it writes. No access to users, sessions, sign-in state, memberships,
  administrator grants, the audit trail or copilot conversations.

Grants are derived from the code below and applied by ``axiom-migrate`` after every upgrade,
so a new table can never be reachable by accident: an unclassified table is refused.

API and runner processes check their own role when they start and refuse superusers,
roles that may create roles or databases, replicate or bypass row security, and members of
the server-file, all-data and managed-service administrator roles. With
``AXIOM_DATABASE_MIGRATIONS=external`` they also refuse a role that owns tables, the schema
or the database, or that may create objects in them.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from typing import Any

from sqlalchemy import Connection, Engine, text

from axiom_api.persistence.models import Base

FULL = ("SELECT", "INSERT", "UPDATE", "DELETE")
# Predefined and managed-service roles whose members can read or write files on the database
# server, run programs there, read or write every table, or administer the instance.
ADMIN_ROLES = (
    "pg_read_server_files",
    "pg_write_server_files",
    "pg_execute_server_program",
    "pg_read_all_data",
    "pg_write_all_data",
    "pg_signal_backend",
    "pg_checkpoint",
    "pg_maintain",
    "pg_create_subscription",
    "pg_use_reserved_connections",
    "rds_superuser",
    "azure_pg_admin",
    "cloudsqlsuperuser",
    "alloydbsuperuser",
)
VERSION_TABLE = "alembic_version"


class DatabaseRoleError(RuntimeError):
    """The configured database role has more (or other) privileges than it may have."""


APPEND_ONLY = frozenset({"audit_events", "audit_checkpoints"})


def table_privileges() -> dict[str, tuple[tuple[str, ...], tuple[str, ...]]]:
    """table -> (app privileges, worker privileges), for every table Axiom has."""
    from axiom_api.persistence.scope import DENIED, DIRECT, VIA  # noqa: PLC0415

    job_tables = {c.__tablename__ for c in (*DIRECT, *VIA)}
    denied = {c.__tablename__ for c in DENIED}
    worker_extra: dict[str, tuple[str, ...]] = {
        "projects": ("SELECT", "UPDATE"),  # jobs read and touch their own project only
        "connector_secrets": ("SELECT",),  # the runner decrypts the one a job needs
        "artifact_signatures": ("SELECT", "INSERT"),  # written by the runner after a job
        "runner_instances": FULL,  # ADR-027: each runner registers and renews its own row
    }
    out: dict[str, tuple[tuple[str, ...], tuple[str, ...]]] = {}
    for name in Base.metadata.tables:
        # Audit records are append-only for the API role (ADR-023, ADR-029).
        app = ("SELECT", "INSERT") if name in APPEND_ONLY else FULL
        if name in job_tables:
            worker: tuple[str, ...] = FULL
        elif name in worker_extra:
            worker = worker_extra[name]
        elif name in denied:
            worker = ()
        else:
            raise RuntimeError(f"table {name} has no database privilege rule")
        out[name] = (app, worker)
    out[VERSION_TABLE] = (("SELECT",), ("SELECT",))
    return out


@dataclass
class RoleReport:
    """What a connection's role may do; no secrets, addresses or row data."""

    role: str
    superuser: bool
    create_role: bool
    create_database: bool
    replication: bool
    bypass_rls: bool
    admin_memberships: list[str]
    schema: str | None
    owned_objects: int
    owns_schema: bool
    schema_create: bool
    owns_database: bool
    database_create: bool
    tls: bool | None
    tls_version: str | None
    extensions: list[str]
    server_version: int
    problems: list[str] = field(default_factory=list)

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)


def inspect_role(conn: Connection) -> RoleReport:
    """Read the current role's attributes and privileges (all catalog queries, read-only)."""
    row = conn.execute(
        text(
            "SELECT rolname, rolsuper, rolcreaterole, rolcreatedb, rolreplication, rolbypassrls"
            " FROM pg_roles WHERE rolname = current_user"
        )
    ).one()
    memberships = [
        str(r[0])
        for r in conn.execute(
            text(
                "SELECT m.rolname FROM pg_roles m"
                " WHERE m.rolname <> current_user"
                " AND pg_has_role(current_user, m.oid, 'MEMBER')"
                " AND (m.rolsuper OR m.rolcreaterole OR m.rolcreatedb OR m.rolreplication"
                " OR m.rolbypassrls OR m.rolname = ANY(:names))"
                " ORDER BY 1"
            ),
            {"names": list(ADMIN_ROLES)},
        )
    ]
    schema = conn.execute(text("SELECT current_schema()")).scalar()
    owns_schema = schema_create = False
    count = 0
    if schema is not None:
        count = int(
            conn.execute(
                text(
                    "SELECT count(*) FROM pg_class c"
                    " JOIN pg_namespace n ON n.oid = c.relnamespace"
                    " WHERE n.nspname = current_schema()"
                    " AND pg_has_role(current_user, c.relowner, 'USAGE')"
                )
            ).scalar_one()
        )
        owns_schema = bool(
            conn.execute(
                text(
                    "SELECT pg_has_role(current_user, nspowner, 'USAGE') FROM pg_namespace"
                    " WHERE nspname = current_schema()"
                )
            ).scalar_one()
        )
        schema_create = bool(
            conn.execute(text("SELECT has_schema_privilege(current_schema(), 'CREATE')")).scalar()
        )
    db = conn.execute(
        text(
            "SELECT pg_has_role(current_user, datdba, 'USAGE'),"
            " has_database_privilege(current_database(), 'CREATE')"
            " FROM pg_database WHERE datname = current_database()"
        )
    ).one()
    tls_row = conn.execute(
        text("SELECT ssl, version FROM pg_stat_ssl WHERE pid = pg_backend_pid()")
    ).first()
    extensions = [
        f"{r[0]} {r[1]}"
        for r in conn.execute(text("SELECT extname, extversion FROM pg_extension ORDER BY 1"))
    ]
    version = int(conn.execute(text("SHOW server_version_num")).scalar_one())
    return RoleReport(
        role=str(row[0]),
        superuser=bool(row[1]),
        create_role=bool(row[2]),
        create_database=bool(row[3]),
        replication=bool(row[4]),
        bypass_rls=bool(row[5]),
        admin_memberships=memberships,
        schema=None if schema is None else str(schema),
        owned_objects=count,
        owns_schema=owns_schema,
        schema_create=schema_create,
        owns_database=bool(db[0]),
        database_create=bool(db[1]),
        tls=None if tls_row is None else bool(tls_row[0]),
        tls_version=None if tls_row is None or tls_row[1] is None else str(tls_row[1]),
        extensions=extensions,
        server_version=version,
    )


def role_problems(report: RoleReport, *, separated: bool) -> list[str]:
    """Why this role may not run Axiom (empty: it may). ``separated``: the role must not be
    able to change the schema (AXIOM_DATABASE_MIGRATIONS=external)."""
    who = f"The database role {report.role!r}"
    problems: list[str] = []
    for flag, what in (
        (report.superuser, "is a superuser"),
        (report.create_role, "may create roles (CREATEROLE)"),
        (report.create_database, "may create databases (CREATEDB)"),
        (report.replication, "may replicate (REPLICATION)"),
        (report.bypass_rls, "bypasses row security (BYPASSRLS)"),
    ):
        if flag:
            problems.append(f"{who} {what}.")
    if report.admin_memberships:
        problems.append(
            f"{who} is a member of administrative role(s): {', '.join(report.admin_memberships)}."
        )
    if report.schema is None:
        problems.append(f"{who} has no usable schema on its search_path.")
    if separated:
        if report.owned_objects:
            problems.append(f"{who} owns {report.owned_objects} table(s) or other objects.")
        if report.owns_schema:
            problems.append(f"{who} owns the schema {report.schema!r}.")
        if report.schema_create:
            problems.append(f"{who} may create objects in the schema {report.schema!r}.")
        if report.owns_database:
            problems.append(f"{who} owns the database.")
        if report.database_create:
            problems.append(f"{who} may create schemas in the database.")
    return problems


def check_role(engine: Engine, *, separated: bool) -> RoleReport:
    """Refuse to run with a role that may administer the database (raises DatabaseRoleError)."""
    with engine.connect() as conn:
        report = inspect_role(conn)
        conn.rollback()
    report.problems = role_problems(report, separated=separated)
    if report.problems:
        raise DatabaseRoleError(
            " ".join(report.problems)
            + " Connect with the least-privilege role (see docs/deployment/postgresql.md)."
        )
    return report


def apply_grants(conn: Connection, *, app_role: str, worker_role: str) -> dict[str, int]:
    """Give the app and worker roles exactly their table privileges (idempotent).

    Runs as the owner role inside the caller's transaction. Revokes everything first, so a
    privilege removed from the rules above is removed from the database too; a table in the
    schema that has no rule gets no privileges at all.
    """
    prep = conn.dialect.identifier_preparer
    schema = conn.execute(text("SELECT current_schema()")).scalar()
    if schema is None:
        raise DatabaseRoleError("The migration role has no usable schema on its search_path.")
    me = conn.execute(text("SELECT current_user")).scalar_one()
    rules = table_privileges()
    existing = {
        str(r[0])
        for r in conn.execute(
            text("SELECT tablename FROM pg_tables WHERE schemaname = current_schema()")
        )
    }
    missing = sorted(set(rules) - existing)
    if missing:
        raise DatabaseRoleError(f"Tables missing from the schema: {', '.join(missing)}.")
    granted: dict[str, int] = {}
    q_schema = prep.quote_identifier(str(schema))
    for index, role in ((0, app_role), (1, worker_role)):
        if not role:
            continue
        if role == me:
            raise DatabaseRoleError(
                f"The {('app', 'worker')[index]} role must not be the migration (owner) role."
            )
        if (
            conn.execute(text("SELECT 1 FROM pg_roles WHERE rolname = :r"), {"r": role}).first()
            is None
        ):
            raise DatabaseRoleError(f"The role {role!r} does not exist; run provision.sql first.")
        q_role = prep.quote_identifier(role)
        conn.exec_driver_sql(f"GRANT USAGE ON SCHEMA {q_schema} TO {q_role}")
        conn.exec_driver_sql(f"REVOKE CREATE ON SCHEMA {q_schema} FROM {q_role}")
        conn.exec_driver_sql(f"REVOKE ALL ON ALL TABLES IN SCHEMA {q_schema} FROM {q_role}")
        conn.exec_driver_sql(f"REVOKE ALL ON ALL SEQUENCES IN SCHEMA {q_schema} FROM {q_role}")
        conn.exec_driver_sql(f"REVOKE ALL ON ALL FUNCTIONS IN SCHEMA {q_schema} FROM {q_role}")
        count = 0
        for table, privileges in sorted(rules.items()):
            wanted = privileges[index]
            if wanted:
                q_table = f"{q_schema}.{prep.quote_identifier(table)}"
                conn.exec_driver_sql(f"GRANT {', '.join(wanted)} ON TABLE {q_table} TO {q_role}")
                count += 1
        granted[role] = count
    conn.exec_driver_sql(f"REVOKE ALL ON ALL TABLES IN SCHEMA {q_schema} FROM PUBLIC")
    return granted
