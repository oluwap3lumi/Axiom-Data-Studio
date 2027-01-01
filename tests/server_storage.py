"""Run the test suite against server storage: PostgreSQL metadata + S3-compatible blobs.

Off by default (every test uses SQLite and blobs on disk). With the test services running
(``docker compose -f deploy/test/compose.yaml up -d --wait``) and these set::

    AXIOM_TEST_DATABASE_URL=postgresql://axiom:test-only-password@127.0.0.1:55432/axiom
    AXIOM_TEST_S3_ENDPOINT=http://127.0.0.1:58333
    AXIOM_TEST_S3_BUCKET=axiom-test
    AXIOM_TEST_S3_ACCESS_KEY_ID=axiom-test-access
    AXIOM_TEST_S3_SECRET_ACCESS_KEY=axiom-test-only-secret-key

every test's settings get a database of their own (cloned from a migrated template, dropped
at the end of the session) and an object-store key prefix of their own. Either half can be
enabled alone.

ADR-023: the suite runs as production does. The template is migrated by a dedicated owner
role, which grants the app and worker roles their privileges; every test then connects as
the app role with AXIOM_DATABASE_MIGRATIONS=external, so the API and runner code is exercised
without any right to change the schema or the audit trail (tests/pg_provision.py).
"""

from __future__ import annotations

import os
import uuid
from dataclasses import replace
from pathlib import Path
from typing import Any

from sqlalchemy import Engine, create_engine
from sqlalchemy.engine import make_url

from axiom_api.settings import Settings
from tests import pg_provision

ADMIN_URL = os.environ.get("AXIOM_TEST_DATABASE_URL") or ""
S3_BUCKET = os.environ.get("AXIOM_TEST_S3_BUCKET") or ""
TEMPLATE = f"axiom_tmpl_{os.getpid()}"
_created: list[str] = []
_state: dict[str, Any] = {"admin": None, "bucket_ready": False}


def enabled() -> bool:
    return bool(ADMIN_URL or S3_BUCKET)


def _admin_engine() -> Engine:
    if _state["admin"] is None:
        url = make_url(ADMIN_URL).set(drivername="postgresql+pg8000")
        _state["admin"] = create_engine(url, isolation_level="AUTOCOMMIT")
    engine: Engine = _state["admin"]
    return engine


def _role_settings(database: str) -> dict[str, Any]:
    """Settings for one test database: the app role, the owner for migrations and restore."""
    return {
        "database_url": pg_provision.role_url(ADMIN_URL, database, pg_provision.APP),
        "database_migration_url": pg_provision.role_url(ADMIN_URL, database, pg_provision.OWNER),
        "database_migrations": "external",
        "database_app_role": pg_provision.APP,
        "database_worker_role": pg_provision.WORKER,
        "database_allow_loopback_plaintext": True,  # the test container listens on loopback
    }


def fresh_database_settings() -> dict[str, Any]:
    """Settings for a new, migrated, empty metadata database."""
    admin = _admin_engine()
    with admin.connect() as conn:
        if TEMPLATE not in _created:
            pg_provision.ensure_roles(conn)
            conn.exec_driver_sql(f'DROP DATABASE IF EXISTS "{TEMPLATE}" WITH (FORCE)')
            pg_provision.create_database(conn, TEMPLATE)
            _created.append(TEMPLATE)
            from axiom_api.persistence.db import PgOptions, make_postgres_engine
            from axiom_api.persistence.migrate import upgrade
            from axiom_api.persistence.pg_roles import apply_grants

            owner = pg_provision.role_url(ADMIN_URL, TEMPLATE, pg_provision.OWNER)
            engine = make_postgres_engine(owner, PgOptions(allow_loopback_plaintext=True))
            try:
                upgrade(engine)
                with engine.begin() as grant:
                    apply_grants(grant, app_role=pg_provision.APP, worker_role=pg_provision.WORKER)
            finally:
                engine.dispose()
        name = f"axiom_t_{uuid.uuid4().hex[:16]}"
        pg_provision.create_database(conn, name, template=TEMPLATE)
    _created.append(name)
    return _role_settings(name)


def empty_database_settings() -> dict[str, Any]:
    """Settings for a new database with no tables at all (a restore target)."""
    name = f"axiom_t_{uuid.uuid4().hex[:16]}"
    with _admin_engine().connect() as conn:
        pg_provision.ensure_roles(conn)
        pg_provision.create_database(conn, name)
    _created.append(name)
    return _role_settings(name)


def owner_engine(settings: Settings) -> Engine:
    """An engine with the owner role's rights (to set up tampering a role cannot do)."""
    from axiom_api.persistence.db import migration_engine_for

    return migration_engine_for(settings)


def _s3_settings() -> dict[str, Any]:
    """ADR-024: as production runs. Every object is uploaded with SSE-S3 (AES256, which the
    server must confirm) and the bucket must have versioning on. ``AXIOM_TEST_S3_SSE=none``
    is for providers without SSE; the test endpoint is http on loopback."""
    values: dict[str, Any] = {
        "s3_bucket": S3_BUCKET,
        "s3_prefix": f"t-{uuid.uuid4().hex[:16]}/",
        "s3_endpoint": os.environ.get("AXIOM_TEST_S3_ENDPOINT", ""),
        "s3_region": "us-east-1",
        "s3_access_key_id": os.environ.get("AXIOM_TEST_S3_ACCESS_KEY_ID"),
        "s3_secret_access_key": os.environ.get("AXIOM_TEST_S3_SECRET_ACCESS_KEY"),
        "s3_sse": os.environ.get("AXIOM_TEST_S3_SSE", "AES256"),
        "s3_allow_loopback_http": True,
        "s3_versioning": "required",
    }
    if not _state["bucket_ready"]:
        client = s3_client(values)
        existing = {b["Name"] for b in client.list_buckets().get("Buckets", [])}
        if S3_BUCKET not in existing:
            client.create_bucket(Bucket=S3_BUCKET)
        client.put_bucket_versioning(
            Bucket=S3_BUCKET, VersioningConfiguration={"Status": "Enabled"}
        )
        _state["bucket_ready"] = True
    return values


def s3_client(values: dict[str, Any] | Settings) -> Any:
    from axiom_api.objectstore import S3BlobRemote

    settings = values if isinstance(values, Settings) else Settings(home=Path("."), **values)
    return S3BlobRemote._make_client(settings)


def apply(settings: Settings, *, empty_database: bool = False) -> Settings:
    """``settings`` moved onto fresh server storage, if enabled (otherwise unchanged)."""
    changes: dict[str, Any] = {}
    if ADMIN_URL:
        changes.update(empty_database_settings() if empty_database else fresh_database_settings())
    if S3_BUCKET:
        changes.update(_s3_settings())
    return replace(settings, **changes).validated() if changes else settings


def env_for(settings: Settings) -> dict[str, str]:
    """AXIOM_* variables that point a CLI process at ``settings``' server storage."""
    env: dict[str, str] = {}
    if settings.database_url:
        env["AXIOM_DATABASE_URL"] = settings.database_url
        env["AXIOM_DATABASE_MIGRATIONS"] = settings.database_migrations
        env["AXIOM_DATABASE_APP_ROLE"] = settings.database_app_role
        env["AXIOM_DATABASE_WORKER_ROLE"] = settings.database_worker_role
        if settings.database_allow_loopback_plaintext:
            env["AXIOM_DATABASE_ALLOW_LOOPBACK_PLAINTEXT"] = "1"
    if settings.database_migration_url:
        env["AXIOM_DATABASE_MIGRATION_URL"] = settings.database_migration_url
    if settings.s3_bucket:
        env.update(
            {
                "AXIOM_S3_BUCKET": settings.s3_bucket,
                "AXIOM_S3_PREFIX": settings.s3_prefix,
                "AXIOM_S3_ENDPOINT": settings.s3_endpoint,
                "AXIOM_S3_REGION": settings.s3_region,
                "AXIOM_S3_ACCESS_KEY_ID": settings.s3_access_key_id or "",
                "AXIOM_S3_SECRET_ACCESS_KEY": settings.s3_secret_access_key or "",
                "AXIOM_S3_SSE": settings.s3_sse,
                "AXIOM_S3_KMS_KEY_ID": settings.s3_kms_key_id,
                "AXIOM_S3_VERSIONING": settings.s3_versioning,
                "AXIOM_S3_CHECKS": settings.s3_checks,
            }
        )
        if settings.s3_allow_loopback_http:
            env["AXIOM_S3_ALLOW_LOOPBACK_HTTP"] = "1"
    return env


def cleanup() -> None:
    admin: Engine | None = _state["admin"]
    if admin is None:
        return
    with admin.connect() as conn:
        for name in reversed(_created):
            conn.exec_driver_sql(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)')
    _created.clear()
    admin.dispose()
    _state["admin"] = None


def disable_audit_triggers(session: Any) -> None:
    """Simulate a fully privileged operator (table owner or superuser) switching off the
    ADR-029 append-only triggers, inside ``session``'s transaction. After this only the
    hash chain and the signed external checkpoints can show what was changed."""
    from sqlalchemy import text

    if session.get_bind().dialect.name == "postgresql":
        for table in ("audit_events", "audit_checkpoints"):
            session.execute(text(f"ALTER TABLE {table} DISABLE TRIGGER USER"))
        return
    for table in ("audit_events", "audit_checkpoints"):
        for op in ("update", "delete"):
            session.execute(text(f"DROP TRIGGER IF EXISTS {table}_no_{op}"))
