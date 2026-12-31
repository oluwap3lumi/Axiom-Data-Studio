"""ADR-023 PostgreSQL hardening that needs no database: settings, engine options, privilege
rules, role checks and the answers clients get when the database is unavailable.

The same rules run against a real PostgreSQL in tests/integration/test_postgres_hardening.py.
"""

from __future__ import annotations

import logging
import socket
import ssl
import threading
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import exc as sa

from axiom_api.errors import database_unavailable
from axiom_api.main import create_app
from axiom_api.persistence import db
from axiom_api.persistence.models import Base
from axiom_api.persistence.pg_roles import FULL, RoleReport, role_problems, table_privileges
from axiom_api.settings import Settings
from axiom_api.state import AppState

PASSWORD = "db-password-that-must-never-leak"
TOKEN = "test-token-" + "x" * 40


def _settings(tmp_path: Path, **kw: Any) -> Settings:
    return replace(Settings(home=tmp_path), **kw)


PG = "postgresql://axiom_app:pw@db.example.org:5432/axiom"


@pytest.mark.parametrize(
    ("changes", "message"),
    [
        ({"database_url": PG + "?sslmode=disable"}, "query options"),
        ({"database_url": "postgresql:///axiom"}, "must name a host"),
        ({"database_url": "postgresql://u:p@db.example.org"}, "must name a database"),
        ({"database_url": "postgresql://u:p@db.example.org:99999/x"}, "not a valid address"),
        ({"database_migrations": "external"}, "need AXIOM_DATABASE_URL"),
        ({"database_migration_url": PG}, "need AXIOM_DATABASE_URL"),
        ({"database_url": PG, "database_migration_url": "mysql://h/x"}, "MIGRATION_URL must be"),
        ({"database_url": PG, "database_migrations": "sometimes"}, "startup or external"),
        ({"database_app_role": "Axiom-App"}, "lower-case role names"),
        ({"database_app_role": "pg_monitor"}, "not pg_"),
        ({"database_app_role": "axiom", "database_worker_role": "axiom"}, "must differ"),
        ({"database_pool_size": 0}, "POOL_SIZE must be at least 1"),
        ({"database_max_overflow": -1}, "MAX_OVERFLOW must be at least 0"),
        ({"database_pool_size": 150, "database_max_overflow": 60}, "at most 200"),
        ({"database_pool_recycle_s": 10}, "POOL_RECYCLE_S must be at least 60"),
        ({"database_statement_timeout_s": 30, "database_timeout_s": 30}, "less than"),
    ],
)
def test_unsafe_database_settings_are_refused(
    tmp_path: Path, changes: dict[str, Any], message: str
) -> None:
    with pytest.raises(ValueError, match=message):
        _settings(tmp_path, **changes).validated()


def test_database_settings_from_environment(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    env = {
        "AXIOM_HOME": str(tmp_path),
        "AXIOM_DATABASE_URL": "postgresql://axiom_app:" + PASSWORD + "@db.example.org/axiom",
        "AXIOM_DATABASE_MIGRATION_URL": "postgresql://owner:" + PASSWORD + "@db.example.org/axiom",
        "AXIOM_DATABASE_MIGRATIONS": "external",
        "AXIOM_DATABASE_APP_ROLE": "axiom_app",
        "AXIOM_DATABASE_WORKER_ROLE": "axiom_worker",
        "AXIOM_DATABASE_POOL_SIZE": "8",
        "AXIOM_DATABASE_MAX_OVERFLOW": "2",
        "AXIOM_DATABASE_POOL_TIMEOUT_S": "7",
        "AXIOM_DATABASE_POOL_RECYCLE_S": "600",
        "AXIOM_DATABASE_TIMEOUT_S": "20",
        "AXIOM_DATABASE_STATEMENT_TIMEOUT_S": "15",
        "AXIOM_DATABASE_IDLE_TRANSACTION_TIMEOUT_S": "120",
        "AXIOM_DATABASE_ALLOW_LOOPBACK_PLAINTEXT": "1",
    }
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    s = Settings.from_env()
    assert s.database_migrations == "external"
    assert (s.database_app_role, s.database_worker_role) == ("axiom_app", "axiom_worker")
    assert (s.database_pool_size, s.database_max_overflow, s.database_pool_timeout_s) == (8, 2, 7)
    assert (s.database_timeout_s, s.database_statement_timeout_s) == (20, 15)
    assert s.database_idle_transaction_timeout_s == 120 and s.database_allow_loopback_plaintext
    assert PASSWORD not in repr(s)  # neither URL is part of the representation
    monkeypatch.setenv("AXIOM_DATABASE_MIGRATIONS", "never")
    with pytest.raises(ValueError, match="AXIOM_DATABASE_MIGRATIONS"):
        Settings.from_env()


def _capture_engine(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    seen: dict[str, Any] = {}
    real = db.create_engine

    def fake(url: Any, **kw: Any) -> Any:
        seen.clear()
        seen.update(kw, url=url)
        return real("sqlite://")  # never connects to the address under test

    monkeypatch.setattr(db, "create_engine", fake)
    return seen


def test_engine_options_follow_the_settings(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen = _capture_engine(monkeypatch)
    s = _settings(
        tmp_path,
        database_url=PG,
        database_pool_size=7,
        database_max_overflow=3,
        database_pool_timeout_s=9,
        database_pool_recycle_s=900,
        database_timeout_s=12,
        database_statement_timeout_s=10,
    ).validated()
    db.engine_for(s, "runner")
    assert (seen["pool_size"], seen["max_overflow"], seen["pool_timeout"]) == (7, 3, 9)
    assert seen["pool_recycle"] == 900 and seen["pool_pre_ping"] is True
    assert seen["hide_parameters"] is True  # tokens and row values never reach messages
    assert seen["connect_args"]["timeout"] == 12
    assert seen["connect_args"]["application_name"] == "axiom-runner"
    db.engine_for(s, "job")
    assert (seen["pool_size"], seen["max_overflow"]) == (1, 1)
    assert seen["connect_args"]["application_name"] == "axiom-job"
    with pytest.raises(ValueError, match="unknown database purpose"):
        db.engine_for(s, "anything")


def test_migration_engine_uses_the_owner_url_and_no_statement_timeout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen = _capture_engine(monkeypatch)
    owner = "postgresql://axiom_owner:pw@db.example.org:5432/axiom"
    s = _settings(tmp_path, database_url=PG, database_migration_url=owner).validated()
    db.migration_engine_for(s)
    assert seen["url"].username == "axiom_owner"
    assert seen["connect_args"]["application_name"] == "axiom-migrate"
    assert seen["connect_args"]["timeout"] == 3600 and seen["pool_size"] == 1
    opts = db.PgOptions.for_purpose(s, "migrate")
    assert opts.statement_timeout_s == 0
    db.migration_engine_for(replace(s, database_migration_url=None))
    assert seen["url"].username == "axiom_app"  # startup mode: one role does both


@pytest.mark.parametrize(
    ("url", "opts", "tls"),
    [
        ("postgresql://u:p@db.example.org/x", db.PgOptions(allow_loopback_plaintext=True), True),
        ("postgresql://u:p@127.0.0.1/x", db.PgOptions(), True),
        ("postgresql://u:p@localhost/x", db.PgOptions(allow_loopback_plaintext=True), False),
        ("postgresql://u:p@[::1]/x", db.PgOptions(allow_loopback_plaintext=True), False),
        (
            "postgresql://u:p@127.0.0.1/x",
            db.PgOptions(allow_loopback_plaintext=True, ca_file=__file__),
            True,
        ),
    ],
)
def test_tls_is_used_everywhere_except_allowed_loopback(
    monkeypatch: pytest.MonkeyPatch, url: str, opts: db.PgOptions, tls: bool
) -> None:
    seen = _capture_engine(monkeypatch)
    monkeypatch.setattr(db, "tls_context", lambda ca: ssl.create_default_context())
    db.make_postgres_engine(url, opts)
    context = seen["connect_args"]["ssl_context"]
    assert isinstance(context, ssl.SSLContext) if tls else context is False


def test_tls_context_is_verify_full_tls12() -> None:
    context = db.tls_context(None)
    assert context.verify_mode == ssl.CERT_REQUIRED and context.check_hostname
    assert context.minimum_version >= ssl.TLSVersion.TLSv1_2


def test_every_table_has_privilege_rules_and_identity_tables_stay_with_the_api() -> None:
    rules = table_privileges()
    assert set(rules) == {*Base.metadata.tables, "alembic_version"}
    for table, (app, worker) in rules.items():
        assert set(app) <= set(FULL) and set(worker) <= set(FULL), table
    # The audit trail can be added to and read, never changed or removed (ADR-023).
    assert rules["audit_events"] == (("SELECT", "INSERT"), ())
    assert rules["alembic_version"] == (("SELECT",), ("SELECT",))
    for table in (
        "users",
        "user_sessions",
        "auth_requests",
        "admin_grants",
        "project_members",
        "copilot_conversations",
        "copilot_messages",
        "copilot_actions",
    ):
        assert rules[table] == (FULL, ()), table
    assert rules["connector_secrets"][1] == ("SELECT",)
    assert rules["artifact_signatures"][1] == ("SELECT", "INSERT")
    assert rules["jobs"][1] == FULL and rules["projects"][1] == ("SELECT", "UPDATE")


def _report(**kw: Any) -> RoleReport:
    base: dict[str, Any] = {
        "role": "axiom_app",
        "superuser": False,
        "create_role": False,
        "create_database": False,
        "replication": False,
        "bypass_rls": False,
        "admin_memberships": [],
        "schema": "axiom",
        "owned_objects": 0,
        "owns_schema": False,
        "schema_create": False,
        "owns_database": False,
        "database_create": False,
        "tls": True,
        "tls_version": "TLSv1.3",
        "extensions": ["plpgsql 1.0"],
        "server_version": 180007,
    }
    return RoleReport(**{**base, **kw})


def test_role_problems() -> None:
    assert role_problems(_report(), separated=True) == []
    for flag in ("superuser", "create_role", "create_database", "replication", "bypass_rls"):
        assert role_problems(_report(**{flag: True}), separated=False), flag
    member = role_problems(_report(admin_memberships=["pg_write_server_files"]), separated=False)
    assert "pg_write_server_files" in member[0]
    assert role_problems(_report(schema=None), separated=False)
    owner = _report(owned_objects=44, owns_schema=True, schema_create=True)
    assert role_problems(owner, separated=False) == []  # startup mode: one role owns the schema
    assert len(role_problems(owner, separated=True)) == 3
    assert role_problems(_report(owns_database=True), separated=True)
    assert role_problems(_report(database_create=True), separated=True)


class _PgError(Exception):
    def __init__(self, code: str) -> None:
        super().__init__({"S": "ERROR", "C": code, "M": "secret detail " + PASSWORD})


@pytest.mark.parametrize(
    ("exc", "expected"),
    [
        (sa.TimeoutError("QueuePool limit reached"), True),
        (sa.OperationalError("SELECT 1", {}, Exception("connection refused")), True),
        (sa.InterfaceError("SELECT 1", {}, Exception("network")), True),
        (sa.DBAPIError("SELECT 1", {}, _PgError("57014")), True),  # statement timeout
        (sa.DBAPIError("SELECT 1", {}, _PgError("55P03")), True),  # lock timeout
        (sa.DBAPIError("SELECT 1", {}, _PgError("53300")), True),  # too many connections
        (sa.DBAPIError("SELECT 1", {}, _PgError("08006")), True),  # connection failure
        (sa.IntegrityError("INSERT", {}, _PgError("23505")), False),  # a real conflict
        (sa.ProgrammingError("SELECT", {}, _PgError("42501")), False),  # permission denied
        (ValueError("x"), False),
    ],
)
def test_database_unavailable_classification(exc: BaseException, expected: bool) -> None:
    assert database_unavailable(exc) is expected


def test_database_outage_answers_503_without_secrets(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """A database that cannot be reached: fixed 503 answers; no address, role or password."""
    settings = Settings(
        home=tmp_path / "home",
        allowed_hosts=("testserver",),
        service_token=TOKEN,
    )
    state = AppState.build(settings)
    try:
        # Nothing listens on port 1; the role name and password must appear nowhere.
        down = db.make_postgres_engine(
            f"postgresql://secret_role_name:{PASSWORD}@127.0.0.1:1/secret_db_name",
            db.PgOptions(allow_loopback_plaintext=True, timeout_s=3),
        )
        state.engine = down
        state.sessions = db.make_session_factory(down)
        caplog.set_level(logging.DEBUG)
        app = create_app(settings, state)
        # Handled errors only: a database outage must not escape as a server exception.
        with TestClient(app, headers={"Authorization": f"Bearer {TOKEN}"}) as client:
            health = client.get("/api/v1/health")
            listing = client.get("/api/v1/projects")
        for res in (health, listing):
            assert res.status_code == 503, res.text
            assert res.json()["code"] == "database_unavailable"
            assert res.headers["Retry-After"] == "5"
            for secret in (PASSWORD, "secret_role_name", "secret_db_name", "127.0.0.1:1"):
                assert secret not in res.text
        assert PASSWORD not in caplog.text and "secret_role_name" not in caplog.text
        assert "database unavailable" in caplog.text
        down.dispose()
    finally:
        state.engine.dispose()


def test_a_server_without_tls_is_refused_not_used_in_plaintext() -> None:
    """A PostgreSQL server with ssl=off answers the client's TLS request with 'N'. Axiom must
    then give up, never continue without encryption (pg8000's default would)."""
    listener = socket.create_server(("127.0.0.1", 0))
    port = listener.getsockname()[1]
    received: list[bytes] = []

    def serve() -> None:
        conn, _ = listener.accept()
        with conn:
            received.append(conn.recv(8))  # SSLRequest: length 8, code 80877103
            conn.sendall(b"N")
            received.append(conn.recv(1024))  # anything sent after the refusal

    thread = threading.Thread(target=serve, daemon=True)
    thread.start()
    engine = db.make_postgres_engine(
        f"postgresql://axiom_app:{PASSWORD}@127.0.0.1:{port}/axiom", db.PgOptions(timeout_s=5)
    )
    try:
        with pytest.raises(sa.InterfaceError, match="Server refuses SSL"), engine.connect():
            pass
    finally:
        engine.dispose()
        thread.join(5)
        listener.close()
    assert received[0] == (8).to_bytes(4, "big") + (80877103).to_bytes(4, "big")
    assert received[1] == b""  # no startup message, no user name, no password in plaintext
