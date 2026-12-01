"""P2.4 gate: malicious SQL is blocked (policy AND runtime lockdown); bounded SELECT works."""

from __future__ import annotations

from pathlib import Path

import pytest

from axiom_engine.errors import EngineError
from axiom_engine.sql_workspace.policy import check_alias, check_query
from axiom_engine.sql_workspace.runner import QueryLimits, run_query
from axiom_engine.storage.local import LocalArtifactStore
from tests.conftest import FIXTURES
from tests.workflow_helpers import ORDERS_TYPES, MemResolver, snapshot

ALLOWED = {"orders"}


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT * FROM read_csv('C:/Windows/win.ini')",
        "SELECT * FROM read_parquet('/etc/passwd')",
        "SELECT * FROM 'secrets.csv'",
        'SELECT * FROM "secrets.csv"',
        "SELECT * FROM glob('*')",
        "SELECT 1; SELECT 2",
        "SELECT * FROM orders; DROP TABLE orders",
        "COPY orders TO 'out.csv'",
        "ATTACH 'other.db'",
        "INSTALL httpfs",
        "LOAD httpfs",
        "PRAGMA database_list",
        "SET enable_external_access = true",
        "CREATE TABLE x AS SELECT 1",
        "INSERT INTO orders VALUES (1)",
        "DELETE FROM orders",
        "SELECT * FROM information_schema.tables",
        "SELECT * FROM main.orders",
        "SELECT * FROM duckdb_tables()",
        "SELECT * FROM duckdb_settings()",
        "SELECT current_setting('memory_limit')",
        "SELECT getenv('PATH')",
        "SELECT * FROM customers",
        "WITH x AS (SELECT * FROM read_text('a.txt')) SELECT * FROM x",
        "SELECT (SELECT count(*) FROM pragma_database_list())",
    ],
)
def test_policy_rejects_dangerous_queries(sql: str) -> None:
    with pytest.raises(EngineError) as err:
        check_query(sql, ALLOWED)
    assert err.value.code in {"sql_rejected", "sql_parse_error"}


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT * FROM orders",
        "SELECT status, count(*) AS n, sum(amount) AS total FROM orders GROUP BY status "
        "ORDER BY n DESC",
        "WITH paid AS (SELECT * FROM orders WHERE status = 'paid') SELECT customer_id, "
        "avg(amount) FROM paid GROUP BY 1",
        "SELECT order_id, row_number() OVER (PARTITION BY customer_id ORDER BY "
        "order_date) AS rn FROM orders",
        "SELECT lower(status), coalesce(amount, 0), date_trunc('month', order_date) FROM "
        "orders -- comment",
        "SELECT * FROM orders WHERE amount BETWEEN 10 AND 100 AND status IN ('paid') LIMIT 3",
        "SELECT a.order_id FROM orders a JOIN orders b ON a.order_id = b.order_id",
    ],
)
def test_policy_accepts_legitimate_queries(sql: str) -> None:
    checked = check_query(sql, ALLOWED)
    assert checked.relations == ("orders",)
    assert "--" not in checked.sql  # regenerated without comments: safe to wrap


def test_alias_rules() -> None:
    assert check_alias("orders_2024") == "orders_2024"
    for bad in ("Orders", "1x", "a-b", 'x"; drop', ""):
        with pytest.raises(EngineError):
            check_alias(bad)


@pytest.fixture(scope="module")
def orders_path(tmp_path_factory: pytest.TempPathFactory) -> Path:
    tmp = tmp_path_factory.mktemp("sqlws")
    store = LocalArtifactStore(tmp / "ws")
    resolver = MemResolver()
    vid = snapshot(store, resolver, FIXTURES / "orders.csv", ORDERS_TYPES, tmp)
    return store.resolve(resolver.refs[vid].locator)


def test_legitimate_bounded_query_runs(orders_path: Path) -> None:
    checked = check_query(
        "SELECT status, count(*) AS n, sum(amount) AS total FROM orders GROUP BY status "
        "ORDER BY status",
        ALLOWED,
    )
    res = run_query(checked.sql, {"orders": orders_path}, QueryLimits(max_rows=100, timeout_s=60))
    assert res.columns == ["status", "n", "total"]
    assert res.rows == [["paid", 7, "651.50"], ["refunded", 1, "45.25"]]  # 696.75 - 45.25 = 651.50
    assert not res.truncated
    capped = run_query(
        "SELECT * FROM orders", {"orders": orders_path}, QueryLimits(max_rows=3, timeout_s=60)
    )
    assert len(capped.rows) == 3 and capped.truncated


def test_runtime_lockdown_blocks_file_access_even_without_policy(
    orders_path: Path, tmp_path: Path
) -> None:
    secret = tmp_path / "secret.csv"
    secret.write_text("password\nhunter2\n", encoding="utf-8")
    for sql in (
        f"SELECT * FROM read_csv('{secret.as_posix()}')",
        f"SELECT * FROM '{secret.as_posix()}'",
    ):
        with pytest.raises(EngineError) as err:
            run_query(sql, {"orders": orders_path}, QueryLimits(timeout_s=60))
        assert err.value.code == "query_failed"
        assert "hunter2" not in err.value.message


def test_timeout_kills_runaway_query(orders_path: Path) -> None:
    runaway = "SELECT count(*) FROM range(1000000000000) a, range(1000000) b"
    with pytest.raises(EngineError) as err:
        run_query(runaway, {"orders": orders_path}, QueryLimits(timeout_s=3))
    assert err.value.code == "query_timeout"


def test_oversized_table_refused(orders_path: Path) -> None:
    with pytest.raises(EngineError) as err:
        run_query("SELECT 1", {"orders": orders_path}, QueryLimits(max_table_rows=5, timeout_s=60))
    assert err.value.code == "table_too_large"
