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


def _url_for(database: str) -> str:
    url = make_url(ADMIN_URL).set(drivername="postgresql+pg8000", database=database)
    return url.render_as_string(hide_password=False)


def fresh_database_url() -> str:
    """A new, migrated, empty metadata database."""
    admin = _admin_engine()
    with admin.connect() as conn:
        if TEMPLATE not in _created:
            conn.exec_driver_sql(f'DROP DATABASE IF EXISTS "{TEMPLATE}" WITH (FORCE)')
            conn.exec_driver_sql(f'CREATE DATABASE "{TEMPLATE}"')
            _created.append(TEMPLATE)
            from axiom_api.persistence.db import make_postgres_engine
            from axiom_api.persistence.migrate import upgrade

            engine = make_postgres_engine(_url_for(TEMPLATE))
            try:
                upgrade(engine)
            finally:
                engine.dispose()
        name = f"axiom_t_{uuid.uuid4().hex[:16]}"
        conn.exec_driver_sql(f'CREATE DATABASE "{name}" TEMPLATE "{TEMPLATE}"')
    _created.append(name)
    return _url_for(name)


def empty_database_url() -> str:
    """A new database with no tables at all (a restore target)."""
    name = f"axiom_t_{uuid.uuid4().hex[:16]}"
    with _admin_engine().connect() as conn:
        conn.exec_driver_sql(f'CREATE DATABASE "{name}"')
    _created.append(name)
    return _url_for(name)


def _s3_settings() -> dict[str, Any]:
    values: dict[str, Any] = {
        "s3_bucket": S3_BUCKET,
        "s3_prefix": f"t-{uuid.uuid4().hex[:16]}/",
        "s3_endpoint": os.environ.get("AXIOM_TEST_S3_ENDPOINT", ""),
        "s3_region": "us-east-1",
        "s3_access_key_id": os.environ.get("AXIOM_TEST_S3_ACCESS_KEY_ID"),
        "s3_secret_access_key": os.environ.get("AXIOM_TEST_S3_SECRET_ACCESS_KEY"),
    }
    if not _state["bucket_ready"]:
        client = s3_client(values)
        existing = {b["Name"] for b in client.list_buckets().get("Buckets", [])}
        if S3_BUCKET not in existing:
            client.create_bucket(Bucket=S3_BUCKET)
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
        changes["database_url"] = empty_database_url() if empty_database else fresh_database_url()
    if S3_BUCKET:
        changes.update(_s3_settings())
    return replace(settings, **changes).validated() if changes else settings


def env_for(settings: Settings) -> dict[str, str]:
    """AXIOM_* variables that point a CLI process at ``settings``' server storage."""
    env: dict[str, str] = {}
    if settings.database_url:
        env["AXIOM_DATABASE_URL"] = settings.database_url
    if settings.s3_bucket:
        env.update(
            {
                "AXIOM_S3_BUCKET": settings.s3_bucket,
                "AXIOM_S3_PREFIX": settings.s3_prefix,
                "AXIOM_S3_ENDPOINT": settings.s3_endpoint,
                "AXIOM_S3_REGION": settings.s3_region,
                "AXIOM_S3_ACCESS_KEY_ID": settings.s3_access_key_id or "",
                "AXIOM_S3_SECRET_ACCESS_KEY": settings.s3_secret_access_key or "",
            }
        )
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
