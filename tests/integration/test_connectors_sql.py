"""P8.4 database connectors against real PostgreSQL and SQL Server (test containers).

Runs only with the test services up (``AXIOM_TEST_SERVICES=1``, deploy/test/compose.yaml:
``source-postgres`` and ``sqlserver``). Each test makes its own schema, tables and a login
that may only read that schema, and removes them afterwards.
"""

from __future__ import annotations

import os
import secrets
from collections.abc import Callable, Iterator
from dataclasses import dataclass, replace
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from axiom_api.connectors import net_policy
from axiom_api.connectors import sql as sqlc
from axiom_api.connectors.contracts import PostgresConfig
from axiom_api.main import create_app
from axiom_api.settings import Settings
from axiom_api.state import AppState
from axiom_engine.errors import EngineError
from axiom_runner.worker import Runner
from tests import server_storage
from tests.conftest import TOKEN, _local_settings, drain

pytestmark = [
    pytest.mark.services,
    pytest.mark.skipif(
        os.environ.get("AXIOM_TEST_SERVICES") != "1",
        reason="needs deploy/test/compose.yaml running and AXIOM_TEST_SERVICES=1",
    ),
]

PG_PORT, MS_PORT = 55433, 51433
MS_DB = "axiom_src"


@dataclass
class Source:
    kind: str
    port: int
    database: str
    schema: str
    user: str
    password: str
    run: Callable[[str], None]  # admin statement in the test database
    timestamp: str
    boolean: str
    binary: str
    true: str


def _pg_admin() -> Any:
    import pg8000.dbapi

    conn = pg8000.dbapi.connect(
        user="source_admin",
        password="test-only-source-password",
        host="127.0.0.1",
        port=PG_PORT,
        database="source",
    )
    conn.autocommit = True
    return conn


def _ms_admin(database: str = "master") -> Any:
    import pytds

    return pytds.connect(
        dsn="127.0.0.1",
        port=MS_PORT,
        database=database,
        user="sa",
        password="Test-only-Passw0rd",
        autocommit=True,
        login_timeout=30,
    )


def _exec(conn: Any) -> Callable[[str], None]:
    def run(statement: str) -> None:
        cur = conn.cursor()
        cur.execute(statement)
        cur.close()

    return run


@pytest.fixture(params=["postgresql", "sqlserver"])
def source(request: pytest.FixtureRequest) -> Iterator[Source]:
    tag = secrets.token_hex(4)
    schema, user = f"t_{tag}", f"reader_{tag}"
    password = "Rd-" + secrets.token_urlsafe(12) + "9a"
    if request.param == "postgresql":
        conn = _pg_admin()
        run = _exec(conn)
        run(f"CREATE SCHEMA {schema}")
        run(f"CREATE ROLE {user} LOGIN PASSWORD '{password}'")
        run(f"GRANT USAGE ON SCHEMA {schema} TO {user}")
        run(f"ALTER DEFAULT PRIVILEGES IN SCHEMA {schema} GRANT SELECT ON TABLES TO {user}")
        yield Source(
            "postgresql",
            PG_PORT,
            "source",
            schema,
            user,
            password,
            run,
            "timestamp",
            "boolean",
            "bytea",
            "true",
        )
        run(f"DROP SCHEMA {schema} CASCADE")
        run(f"DROP OWNED BY {user}")
        run(f"DROP ROLE {user}")
        conn.close()
    else:
        master = _ms_admin()
        _exec(master)(f"IF DB_ID('{MS_DB}') IS NULL CREATE DATABASE {MS_DB}")
        _exec(master)(f"CREATE LOGIN {user} WITH PASSWORD = '{password}', CHECK_POLICY = OFF")
        conn = _ms_admin(MS_DB)
        run = _exec(conn)
        run(f"CREATE SCHEMA {schema}")
        run(f"CREATE USER {user} FOR LOGIN {user}")
        run(f"GRANT SELECT ON SCHEMA::{schema} TO {user}")
        yield Source(
            "sqlserver",
            MS_PORT,
            MS_DB,
            schema,
            user,
            password,
            run,
            "datetime2",
            "bit",
            "varbinary(16)",
            "1",
        )
        cur = conn.cursor()
        cur.execute("SELECT name FROM sys.tables WHERE schema_id = SCHEMA_ID(%s)", (schema,))
        for (name,) in cur.fetchall():
            run(f"DROP TABLE {schema}.{name}")
        run(f"DROP SCHEMA {schema}")
        run(f"DROP USER {user}")
        conn.close()
        _exec(master)(f"DROP LOGIN {user}")
        master.close()


def _seed(src: Source) -> None:
    src.run(
        f"CREATE TABLE {src.schema}.items (id int PRIMARY KEY, name varchar(50), "
        f"amount numeric(10,2), updated {src.timestamp}, active {src.boolean}, "
        f"raw {src.binary})"
    )
    src.run(
        f"INSERT INTO {src.schema}.items VALUES "
        f"(1, 'one', 1.10, '2026-01-01 10:00:00', {src.true}, NULL), "
        f"(2, 'two', NULL, '2026-01-02 10:00:00', {src.true}, NULL), "
        f"(3, NULL, 3.33, '2026-01-03 10:00:00', NULL, NULL)"
    )


def _config(src: Source, **kw: Any) -> dict[str, Any]:
    return {
        "kind": src.kind,
        "host": "127.0.0.1",
        "port": src.port,
        "database": src.database,
        "user": src.user,
        "tls": "off",  # the test containers have no certificates; allowed on loopback only
        **kw,
    }


def _setup(
    client: TestClient, src: Source, load: dict[str, Any], password: str | None = None
) -> tuple[str, str, str]:
    pid = client.post(
        "/api/v1/projects", json={"name": f"SQL {src.kind} {secrets.token_hex(3)}"}
    ).json()["id"]
    secret = client.post(
        f"/api/v1/projects/{pid}/secrets",
        json={"name": "reader", "value": password or src.password},
    ).json()
    conn = client.post(
        f"/api/v1/projects/{pid}/connections",
        json={"name": "Source", "config": _config(src), "secret_id": secret["id"]},
    )
    assert conn.status_code == 201, conn.text
    cid = conn.json()["id"]
    created = client.post(
        f"/api/v1/connections/{cid}/dataset-sources",
        json={
            "dataset_name": "Items",
            "source": {"kind": "table", "schema_name": src.schema, "table": "items"},
            "load": load,
        },
    )
    assert created.status_code == 201, created.text
    return pid, cid, created.json()["id"]


def _load(client: TestClient, runner: Runner, sid: str) -> dict[str, Any]:
    job_id = client.post(f"/api/v1/dataset-sources/{sid}/runs").json()["id"]
    drain(runner)
    return dict(client.get(f"/api/v1/jobs/{job_id}").json())


def _rows(client: TestClient, version_id: str) -> list[dict[str, Any]]:
    body = client.get(f"/api/v1/dataset-versions/{version_id}/preview?limit=50").json()
    return [dict(zip(body["columns"], row, strict=True)) for row in body["rows"]]


def test_health_check_lists_tables_and_maps_failures(
    source: Source, client: TestClient, runner: Runner
) -> None:
    _seed(source)
    _, cid, _ = _setup(client, source, {})
    job_id = client.post(f"/api/v1/connections/{cid}/check").json()["id"]
    drain(runner)
    job = client.get(f"/api/v1/jobs/{job_id}").json()
    assert job["state"] == "succeeded", job["error_code"]
    assert {"schema": source.schema, "table": "items", "type": "BASE TABLE"} in job["result"][
        "tables"
    ]
    assert client.get(f"/api/v1/connections/{cid}").json()["health_status"] == "ok"

    _, bad, _ = _setup(client, source, {}, password="not-the-password")
    job_id = client.post(f"/api/v1/connections/{bad}/check").json()["id"]
    drain(runner)
    job = client.get(f"/api/v1/jobs/{job_id}").json()
    assert job["state"] == "failed" and job["error_code"] == "connector_auth_failed"
    assert "not-the-password" not in str(job)


def test_full_then_incremental_loads(source: Source, client: TestClient, runner: Runner) -> None:
    _seed(source)
    _, _, sid = _setup(
        client,
        source,
        {"mode": "incremental", "key_columns": ["id"], "watermark_column": "updated"},
    )
    first = _load(client, runner, sid)
    assert first["state"] == "succeeded", (first["error_code"], first["error_details"])
    result = first["result"]
    assert result["rows"] == 3
    assert result["warnings"][0]["code"] == "columns_skipped"  # the binary column
    assert result["warnings"][0]["columns"] == ["raw"]
    assert result["watermark"]["value"] == "2026-01-03T10:00:00"
    rows = {int(r["id"]): r for r in _rows(client, result["dataset_version_id"])}
    assert rows[1]["name"] == "one" and Decimal(str(rows[1]["amount"])) == Decimal("1.10")
    assert rows[2]["amount"] is None and rows[3]["name"] is None  # nulls preserved
    assert rows[1]["active"] is True and rows[3]["active"] is None

    again = _load(client, runner, sid)["result"]
    assert again["unchanged"] is True and again["rows_read"] == 1  # the boundary row only

    source.run(
        f"UPDATE {source.schema}.items SET name = 'two!', updated = '2026-01-05 00:00:00' "
        "WHERE id = 2"
    )
    source.run(
        f"INSERT INTO {source.schema}.items VALUES "
        f"(4, 'four', 4.00, '2026-01-04 00:00:00', {source.true}, NULL)"
    )
    third = _load(client, runner, sid)
    assert third["state"] == "succeeded", third["error_code"]
    result = third["result"]
    assert result["unchanged"] is False and result["rows"] == 4 and result["rows_read"] == 3
    rows = {int(r["id"]): r for r in _rows(client, result["dataset_version_id"])}
    assert rows[2]["name"] == "two!" and rows[1]["name"] == "one"


def test_schema_drift_fails_the_load(source: Source, client: TestClient, runner: Runner) -> None:
    _seed(source)
    _, cid, sid = _setup(client, source, {"key_columns": ["id"]})
    assert _load(client, runner, sid)["state"] == "succeeded"
    source.run(f"ALTER TABLE {source.schema}.items DROP COLUMN name")
    job = _load(client, runner, sid)
    assert job["state"] == "failed" and job["error_code"] == "connector_schema_drift"
    assert job["error_details"]["removed"] == ["name"]
    health = client.get(f"/api/v1/connections/{cid}").json()
    assert health["health_status"] == "failed"


def test_unreadable_table_is_not_found(source: Source, client: TestClient, runner: Runner) -> None:
    _seed(source)
    _, _, sid = _setup(client, source, {})
    source.run(f"CREATE SCHEMA {source.schema}_hidden")
    try:
        source.run(f"CREATE TABLE {source.schema}_hidden.secret (id int)")
        cid = client.get(f"/api/v1/dataset-sources/{sid}").json()["connection_id"]
        hidden = client.post(
            f"/api/v1/connections/{cid}/dataset-sources",
            json={
                "dataset_name": "Hidden",
                "source": {
                    "kind": "table",
                    "schema_name": f"{source.schema}_hidden",
                    "table": "secret",
                },
            },
        ).json()["id"]
        job = _load(client, runner, hidden)
        assert job["state"] == "failed" and job["error_code"] == "connector_not_found"
    finally:
        source.run(f"DROP TABLE {source.schema}_hidden.secret")
        source.run(f"DROP SCHEMA {source.schema}_hidden")


def test_postgres_sessions_are_read_only(settings: Settings) -> None:
    conn = _pg_admin()
    try:
        cfg = PostgresConfig(
            kind="postgresql",
            host="127.0.0.1",
            port=PG_PORT,
            database="source",
            user="source_admin",
            tls="off",
        )
        access = sqlc.Access(
            policy=net_policy(settings),
            password="test-only-source-password",
            timeout_s=10,
            ca_file=None,
        )
        with sqlc.connect(cfg, access) as db:  # even an admin login cannot write here
            cur = db.cursor()
            with pytest.raises(Exception, match="read-only"):
                cur.execute("CREATE TABLE axiom_should_not_exist (id int)")
    finally:
        conn.close()


@pytest.fixture
def process_settings(tmp_path: Path) -> Settings:
    return server_storage.apply(replace(_local_settings(tmp_path), job_isolation="process"))


def test_postgres_load_in_the_sandboxed_job_process(process_settings: Settings) -> None:
    conn = _pg_admin()
    tag = secrets.token_hex(4)
    src = Source(
        "postgresql",
        PG_PORT,
        "source",
        f"t_{tag}",
        f"reader_{tag}",
        "Rd-" + tag + "x9",
        _exec(conn),
        "timestamp",
        "boolean",
        "bytea",
        "true",
    )
    src.run(f"CREATE SCHEMA {src.schema}")
    src.run(f"CREATE ROLE {src.user} LOGIN PASSWORD '{src.password}'")
    src.run(f"GRANT USAGE ON SCHEMA {src.schema} TO {src.user}")
    src.run(f"ALTER DEFAULT PRIVILEGES IN SCHEMA {src.schema} GRANT SELECT ON TABLES TO {src.user}")
    state = AppState.build(process_settings)
    try:
        _seed(src)
        with TestClient(
            create_app(process_settings, state), headers={"Authorization": f"Bearer {TOKEN}"}
        ) as client:
            _, _, sid = _setup(client, src, {"key_columns": ["id"]})
            job = _load(client, Runner(state), sid)
            assert job["state"] == "succeeded", (job["error_code"], job["error_details"])
            assert job["result"]["rows"] == 3
            usage = client.get(f"/api/v1/runs/{job['run_id']}").json()["resource_usage"]
            if str(usage["sandbox"].get("mechanism", "")).startswith("landlock"):
                assert str(PG_PORT) in usage["sandbox"]["network"]
    finally:
        state.engine.dispose()
        src.run(f"DROP SCHEMA {src.schema} CASCADE")
        src.run(f"DROP OWNED BY {src.user}")
        src.run(f"DROP ROLE {src.user}")
        conn.close()


def test_errors_never_carry_the_password(settings: Settings) -> None:
    cfg = PostgresConfig(
        kind="postgresql",
        host="127.0.0.1",
        port=PG_PORT,
        database="source",
        user="source_admin",
        tls="off",
    )
    access = sqlc.Access(
        policy=net_policy(settings), password="wrong-" + "p" * 10, timeout_s=10, ca_file=None
    )
    with pytest.raises(EngineError) as info, sqlc.connect(cfg, access):
        pass
    assert info.value.code == "connector_auth_failed"
    assert "wrong-" not in str(info.value.details) and "wrong-" not in info.value.message
