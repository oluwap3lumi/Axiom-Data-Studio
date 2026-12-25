"""P8.4 connector building blocks: address checks, secret encryption, contracts and the loader."""

from __future__ import annotations

import datetime as dt
import ipaddress
from decimal import Decimal
from pathlib import Path
from typing import Any

import duckdb
import pytest
from pydantic import TypeAdapter, ValidationError

from axiom_api import secrets_store
from axiom_api.connectors import connection_port
from axiom_api.connectors import load as loader
from axiom_api.connectors.contracts import ConnectionConfig, LoadSpec, RestSource
from axiom_api.connectors.netguard import NetPolicy, TargetRefusedError, endpoints
from axiom_engine.errors import EngineError
from axiom_engine.execution.context import ExecutionContext, ResourceLimits

CONFIG: TypeAdapter[Any] = TypeAdapter(ConnectionConfig)


def resolver(table: dict[str, list[str]]):  # type: ignore[no-untyped-def]
    def resolve(host: str, port: int) -> list[str]:
        try:
            return [str(ipaddress.ip_address(host))]  # literals resolve to themselves
        except ValueError:
            pass
        if host not in table:
            raise EngineError("connector_unreachable", "no such host")
        return table[host]

    return resolve


HOSTS = {
    "public.example": ["93.184.215.14"],
    "inside.example": ["10.1.2.3"],
    "mixed.example": ["93.184.215.14", "192.168.0.10"],  # rebinding-style answer
    "mapped.example": ["::ffff:10.0.0.1"],
    "meta.example": ["169.254.169.254"],
    "loop.example": ["127.0.0.1"],
    "db.internal": ["10.9.9.9"],
    "zero.example": ["0.0.0.0"],  # noqa: S104 - an answer, not a bind
    "empty.example": [],
}


def server_policy(**kw: Any) -> NetPolicy:
    return NetPolicy(allow_private=False, resolver=resolver(HOSTS), **kw)


def reason(policy: NetPolicy, host: str, port: int = 443) -> str:
    with pytest.raises(TargetRefusedError) as info:
        policy.check(host, port)
    return str(info.value.details["reason"])


# --- netguard -------------------------------------------------------------------------------
def test_server_mode_refuses_private_and_metadata_addresses() -> None:
    policy = server_policy()
    assert policy.check("public.example", 443) == [ipaddress.ip_address("93.184.215.14")]
    assert reason(policy, "inside.example") == "private_address"
    assert reason(policy, "loop.example") == "private_address"
    assert reason(policy, "mixed.example") == "private_address"  # every address must pass
    assert reason(policy, "mapped.example") == "private_address"  # IPv4-mapped IPv6
    assert reason(policy, "meta.example") == "link_local"
    assert reason(policy, "zero.example") == "not_routable"
    assert reason(policy, "empty.example") == "no_address"


def test_allow_list_by_name_and_network() -> None:
    by_name = server_policy(allowed=("inside.example",))
    assert by_name.check("inside.example", 5432)
    assert reason(by_name, "db.internal") == "private_address"
    by_net = server_policy(allowed=("10.0.0.0/8",))
    assert by_net.check("db.internal", 5432)
    assert reason(by_net, "meta.example") == "link_local"  # not covered by 10/8


def test_local_mode_allows_private_but_never_metadata_or_axiom_itself() -> None:
    policy = NetPolicy(
        allow_private=True,
        resolver=resolver(HOSTS),
        reserved=endpoints(
            ["postgresql://u@db.internal:5432/axiom", "http://127.0.0.1:8000"],
            {"postgresql": 5432, "http": 80},
        ),
    )
    assert policy.check("inside.example", 5432)
    assert policy.check("loop.example", 5433)  # another port on this computer is fine
    assert reason(policy, "loop.example", 8000) == "axiom_service"
    assert reason(policy, "db.internal", 5432) == "axiom_service"
    assert reason(policy, "meta.example") == "link_local"
    allowed = NetPolicy(allow_private=True, resolver=resolver(HOSTS), allowed=("meta.example",))
    assert allowed.check("meta.example", 80)


# --- secrets --------------------------------------------------------------------------------
def test_secret_round_trip_binds_id_project_and_key() -> None:
    key, other = b"k" * 32, b"o" * 32
    blob, kid = secrets_store.encrypt(key, "s1", "p1", "pa55word")
    assert b"pa55word" not in blob
    assert secrets_store.decrypt(key, "s1", "p1", blob, kid) == "pa55word"
    with pytest.raises(EngineError) as moved:
        secrets_store.decrypt(key, "s1", "p2", blob, kid)  # copied to another project
    assert moved.value.code == "secret_corrupt"
    with pytest.raises(EngineError) as swapped:
        secrets_store.decrypt(key, "s2", "p1", blob, kid)  # pasted onto another secret
    assert swapped.value.code == "secret_corrupt"
    tampered = blob[:-1] + bytes([blob[-1] ^ 1])
    with pytest.raises(EngineError) as bad:
        secrets_store.decrypt(key, "s1", "p1", tampered, kid)
    assert bad.value.code == "secret_corrupt"
    with pytest.raises(EngineError) as wrong:
        secrets_store.decrypt(other, "s1", "p1", blob, kid)
    assert wrong.value.code == "secrets_key_mismatch"
    with pytest.raises(EngineError):
        secrets_store.encrypt(key, "s1", "p1", "")


# --- contracts ------------------------------------------------------------------------------
def test_connection_configs_are_validated() -> None:
    pg = CONFIG.validate_python(
        {"kind": "postgresql", "host": "db.example", "database": "d", "user": "u"}
    )
    assert connection_port(pg.model_dump(mode="json")) == 5432
    with pytest.raises(ValidationError):  # TLS off only on this computer
        CONFIG.validate_python(
            {"kind": "postgresql", "host": "db.example", "database": "d", "user": "u", "tls": "off"}
        )
    assert CONFIG.validate_python(
        {"kind": "sqlserver", "host": "127.0.0.1", "database": "d", "user": "u", "tls": "off"}
    )
    rest = CONFIG.validate_python({"kind": "rest", "base_url": "https://api.example/v1/"})
    assert rest.base_url == "https://api.example/v1"
    assert connection_port(rest.model_dump(mode="json")) == 443
    for bad in (
        "http://api.example",  # http only on this computer
        "https://user:pw@api.example",
        "https://api.example/?token=x",
        "ftp://api.example",
        "https://api.example/a/../b",
    ):
        with pytest.raises(ValidationError):
            CONFIG.validate_python({"kind": "rest", "base_url": bad})
    with pytest.raises(ValidationError):
        RestSource.model_validate({"kind": "rest", "path": "//evil.example/x"})
    with pytest.raises(ValidationError):
        RestSource.model_validate({"kind": "rest", "path": "https://evil.example"})
    with pytest.raises(ValidationError):
        LoadSpec.model_validate({"mode": "incremental", "key_columns": ["id"]})


# --- loader ---------------------------------------------------------------------------------
@pytest.fixture
def ctx(tmp_path: Path) -> ExecutionContext:
    return ExecutionContext(tmp_path, ResourceLimits(threads=1, memory_limit="256MB"))


COLS = [
    ("id", "BIGINT"),
    ("name", "VARCHAR"),
    ("updated", "TIMESTAMP"),
    ("amount", "DECIMAL(10,2)"),
]


def run(  # noqa: PLR0917 - test helper
    ctx: ExecutionContext,
    out: Path,
    rows: list[tuple[Any, ...]],
    spec: LoadSpec,
    previous: Path | None = None,
    cols: list[tuple[str, str]] = COLS,
) -> loader.LoadOutcome:
    con = duckdb.connect()
    try:
        n = loader.create_fresh(con, cols, [rows], max_rows=1000, ctx=ctx)
        return loader.finish(con, spec=spec, previous=previous, out=out, fresh_rows=n)
    finally:
        con.close()


def t(day: int) -> dt.datetime:
    return dt.datetime(2026, 1, day, 12, 0)


def test_full_load_is_deterministic(ctx: ExecutionContext, tmp_path: Path) -> None:
    rows = [(2, "b", t(2), Decimal("2.50")), (1, "a", t(1), None), (3, None, t(3), Decimal("0"))]
    spec = LoadSpec(key_columns=["id"], watermark_column="updated")
    first = run(ctx, tmp_path / "a.parquet", rows, spec)
    second = run(ctx, tmp_path / "b.parquet", list(reversed(rows)), spec)
    assert first.rows == 3
    assert first.path.read_bytes() == second.path.read_bytes()  # same content, same bytes
    assert first.watermark == {"column": "updated", "type": "TIMESTAMP", "value": t(3).isoformat()}
    got = duckdb.sql(f"SELECT * FROM read_parquet('{first.path.as_posix()}')").fetchall()
    assert got[0] == (1, "a", t(1), None)  # nulls kept, rows sorted


def test_incremental_merge_newer_row_wins(ctx: ExecutionContext, tmp_path: Path) -> None:
    spec = LoadSpec(mode="incremental", key_columns=["id"], watermark_column="updated")
    base = run(
        ctx,
        tmp_path / "v1.parquet",
        [(1, "a", t(1), Decimal(1)), (2, "b", t(2), Decimal(2))],
        spec,
    )
    # The source re-sends the boundary row (>= watermark) plus a change and a new row.
    inc = run(
        ctx,
        tmp_path / "v2.parquet",
        [(2, "b", t(2), Decimal(2)), (1, "a2", t(3), Decimal(5)), (3, "c", t(3), None)],
        spec,
        previous=base.path,
    )
    got = duckdb.sql(f"SELECT id, name FROM read_parquet('{inc.path.as_posix()}')").fetchall()
    assert got == [(1, "a2"), (2, "b"), (3, "c")]
    assert inc.fresh_rows == 3 and inc.rows == 3
    assert inc.watermark is not None and inc.watermark["value"] == t(3).isoformat()
    assert loader.watermark_param(inc.watermark) == t(3)


def test_drift_policies(ctx: ExecutionContext, tmp_path: Path) -> None:
    spec = LoadSpec()
    v1 = run(ctx, tmp_path / "v1.parquet", [(1, "a", t(1), Decimal(1))], spec)
    added = [*COLS, ("extra", "VARCHAR")]
    ok = run(ctx, tmp_path / "v2.parquet", [(1, "a", t(1), Decimal(1), "x")], spec, v1.path, added)
    assert ok.drift["added"] == ["extra"]
    with pytest.raises(EngineError) as strict:
        run(
            ctx,
            tmp_path / "v3.parquet",
            [(1, "a", t(1), Decimal(1), "x")],
            LoadSpec(drift_policy="strict"),
            v1.path,
            added,
        )
    assert strict.value.code == "connector_schema_drift"
    with pytest.raises(EngineError) as removed:
        run(ctx, tmp_path / "v4.parquet", [(1, "a")], spec, v1.path, COLS[:2])
    assert removed.value.code == "connector_schema_drift"
    assert removed.value.details["removed"] == ["updated", "amount"]
    retyped = [("id", "VARCHAR"), *COLS[1:]]
    with pytest.raises(EngineError) as changed:
        run(ctx, tmp_path / "v5.parquet", [("1", "a", t(1), Decimal(1))], spec, v1.path, retyped)
    assert changed.value.details["retyped"][0]["column"] == "id"


def test_key_and_limit_checks(ctx: ExecutionContext, tmp_path: Path) -> None:
    spec = LoadSpec(key_columns=["id"])
    with pytest.raises(EngineError) as null:
        run(ctx, tmp_path / "a.parquet", [(None, "a", t(1), None)], spec)
    assert null.value.code == "connector_key_null"
    with pytest.raises(EngineError) as dup:
        run(ctx, tmp_path / "b.parquet", [(1, "a", t(1), None), (1, "b", t(1), None)], spec)
    assert dup.value.code == "connector_key_not_unique"
    with pytest.raises(EngineError) as missing:
        run(ctx, tmp_path / "c.parquet", [(1, "a", t(1), None)], LoadSpec(key_columns=["nope"]))
    assert missing.value.code == "connector_column_missing"
    con = duckdb.connect()
    with pytest.raises(EngineError) as limit:
        rows = [[(i, "x", t(1), None) for i in range(5)]]
        loader.create_fresh(con, COLS, rows, max_rows=4, ctx=ctx)
    assert limit.value.code == "connector_limit_exceeded"
    con.close()
    con = duckdb.connect()
    with pytest.raises(EngineError) as bad:
        loader.create_fresh(con, [("n", "BIGINT")], [[(2**70,)]], max_rows=4, ctx=ctx)
    assert bad.value.code == "connector_bad_value"
    con.close()


def test_json_records_are_typed_without_guessing() -> None:
    records = [
        {"id": 1, "ok": True, "score": 1, "mixed": 1, "note": None},
        {"id": 2, "ok": False, "score": 2.5, "mixed": "x", "extra": "late"},
    ]
    cols, batches, warnings = loader.infer_records(records, max_rows=10)
    assert cols == [
        ("id", "BIGINT"),
        ("ok", "BOOLEAN"),
        ("score", "DOUBLE"),
        ("mixed", "VARCHAR"),
        ("note", "VARCHAR"),
        ("extra", "VARCHAR"),
    ]
    assert [w["column"] for w in warnings] == ["mixed"]
    rows = [r for b in batches for r in b]
    assert rows[0] == (1, True, 1, "1", None, None)
    assert rows[1] == (2, False, 2.5, "x", None, "late")
    with pytest.raises(EngineError):
        loader.infer_records(records, max_rows=1)
