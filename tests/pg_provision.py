"""Least-privilege PostgreSQL roles for tests and the load test (ADR-023).

Mirrors deploy/postgres/provision.sql over an administrator connection (the test container's
superuser), for databases created per test: an owner role that migrates and owns the tables,
an app role (the API) and a worker role (the runner). tests/integration/test_postgres_hardening.py
runs the real provision.sql with psql; this module only exists because the suite creates a
database per test and cannot run psql everywhere. The password is a public test value.
"""

from __future__ import annotations

import contextlib

from sqlalchemy import Connection
from sqlalchemy.engine import make_url
from sqlalchemy.exc import DBAPIError

OWNER, APP, WORKER = "axiom_test_owner", "axiom_test_app", "axiom_test_worker"
PASSWORD = "test-only-role-password"


def ensure_roles(admin: Connection) -> None:
    """The three roles, never administrators (idempotent; ``admin`` is in autocommit)."""
    for role in (OWNER, APP, WORKER):
        exists = admin.exec_driver_sql("SELECT 1 FROM pg_roles WHERE rolname = %s", (role,)).first()
        if exists is None:
            with contextlib.suppress(DBAPIError):  # created meanwhile by another process
                admin.exec_driver_sql(f"CREATE ROLE {role} LOGIN PASSWORD '{PASSWORD}'")
        admin.exec_driver_sql(
            f"ALTER ROLE {role} NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS"
        )


def create_database(admin: Connection, name: str, *, template: str | None = None) -> None:
    """A database owned by the owner role that only the three roles may connect to."""
    clause = f' TEMPLATE "{template}"' if template else ""
    admin.exec_driver_sql(f'CREATE DATABASE "{name}"{clause} OWNER {OWNER}')
    admin.exec_driver_sql(f'REVOKE ALL ON DATABASE "{name}" FROM PUBLIC')
    admin.exec_driver_sql(f'GRANT CONNECT ON DATABASE "{name}" TO {OWNER}, {APP}, {WORKER}')


def role_url(admin_url: str, database: str, role: str) -> str:
    url = make_url(admin_url).set(
        drivername="postgresql+pg8000", database=database, username=role, password=PASSWORD
    )
    return url.render_as_string(hide_password=False)
