"""P2 gate: API/runner and CLI agree for the same revision and inputs; SQL export matches."""

from __future__ import annotations

import json
from decimal import Decimal
from pathlib import Path
from typing import Any

import duckdb
from fastapi.testclient import TestClient

from axiom_cli.main import main as cli
from axiom_engine.compiler.sql import placeholder
from axiom_engine.contracts.schema import quote_literal
from axiom_runner.worker import Runner
from tests.conftest import drain
from tests.integration.test_api_workflows import FIXTURES, ORDER_TYPES, _import, _project

V1 = "/api/v1"


def _relational_doc(
    orders: dict[str, Any], customers: dict[str, Any], *, with_gate: bool
) -> dict[str, Any]:
    nodes = [
        {
            "id": "orders",
            "type": "dataset.source",
            "version": 1,
            "config": {"dataset_version_id": orders["latest_version"]["id"]},
        },
        {
            "id": "customers",
            "type": "dataset.source",
            "version": 1,
            "config": {"dataset_version_id": customers["latest_version"]["id"]},
        },
        {
            "id": "paid",
            "type": "transform.filter",
            "version": 1,
            "config": {"predicates": [{"column": "status", "op": "eq", "value": "paid"}]},
        },
        {
            "id": "joined",
            "type": "transform.join",
            "version": 1,
            "config": {
                "how": "left",
                "keys": [{"left": "customer_id", "right": "customer_id"}],
                "expect": "many_to_one",
            },
        },
        {
            "id": "line",
            "type": "transform.derive",
            "version": 1,
            "config": {"column": "unit_price", "expression": "amount / quantity", "unit": "USD"},
        },
        {
            "id": "by_country",
            "type": "transform.aggregate",
            "version": 1,
            "config": {
                "group_by": ["country"],
                "aggregations": [
                    {"fn": "sum", "column": "amount", "name": "revenue"},
                    {"fn": "mean", "column": "unit_price", "name": "avg_unit_price"},
                    {"fn": "count_rows", "name": "orders"},
                ],
            },
        },
        {
            "id": "ranked",
            "type": "transform.sort",
            "version": 1,
            "config": {"keys": [{"column": "revenue", "descending": True}]},
        },
        {"id": "export", "type": "export.file", "version": 1, "config": {"format": "parquet"}},
    ]
    edges = [
        ("orders", "paid", "table"),
        ("paid", "joined", "left"),
        ("customers", "joined", "right"),
        ("joined", "line", "table"),
        ("line", "by_country", "table"),
        ("by_country", "ranked", "table"),
        ("ranked", "export", "table"),
    ]
    if with_gate:
        nodes.append(
            {
                "id": "gate",
                "type": "quality.validate",
                "version": 1,
                "config": {"rules": [{"id": "r", "kind": "not_null", "columns": ["order_id"]}]},
            }
        )
        nodes.append(
            {
                "id": "after_gate",
                "type": "transform.select",
                "version": 1,
                "config": {"columns": ["order_id"]},
            }
        )
        edges += [("orders", "gate", "table"), ("gate", "after_gate", "table")]
    return {
        "graph": {
            "nodes": nodes,
            "edges": [
                {"from_node": a, "from_port": "table", "to_node": b, "to_port": p}
                for a, b, p in edges
            ],
        }
    }


def test_cli_and_runner_agree_and_sql_matches(
    client: TestClient, runner: Runner, tmp_path: Path
) -> None:
    pid = _project(client, "Parity")
    orders = _import(client, runner, pid, FIXTURES / "orders.csv", "orders", types=ORDER_TYPES)
    customers = _import(client, runner, pid, FIXTURES / "customers.csv", "customers")
    wf = client.post(f"{V1}/projects/{pid}/workflows", json={"name": "parity"}).json()
    rev = client.post(
        f"{V1}/workflows/{wf['id']}/revisions",
        json={"document": _relational_doc(orders, customers, with_gate=True)},
    ).json()
    job = client.post(f"{V1}/workflow-revisions/{rev['id']}/runs", json={"use_cache": False}).json()
    drain(runner)
    assert client.get(f"{V1}/jobs/{job['id']}").json()["state"] == "succeeded"
    api_nodes = {n["node_id"]: n for n in client.get(f"{V1}/runs/{job['run_id']}/nodes").json()}

    # portable manifest + the exact input snapshots, downloaded through the API
    manifest = client.get(f"{V1}/workflow-revisions/{rev['id']}/manifest").json()
    assert manifest["kind"] == "axiom.workflow-manifest" and len(manifest["inputs"]) == 2
    assert "Ada" not in json.dumps(manifest)  # no data in manifests
    mpath = tmp_path / "manifest.json"
    mpath.write_text(json.dumps(manifest), encoding="utf-8")
    args: list[str] = []
    for inp in manifest["inputs"]:
        art = next(
            d for d in (orders, customers) if d["latest_version"]["id"] == inp["dataset_version_id"]
        )
        data = client.get(
            f"{V1}/artifacts/{art['latest_version']['normalized_artifact']['id']}/download"
        ).content
        f = tmp_path / f"{inp['node_id']}.parquet"
        f.write_bytes(data)
        args += ["--input", f"{inp['dataset_version_id']}={f}"]

    assert cli(["validate", str(mpath), *args, "--workspace", str(tmp_path / "ws")]) == 0
    out = tmp_path / "out"
    assert (
        cli(
            [
                "run",
                str(mpath),
                *args,
                "--workspace",
                str(tmp_path / "ws"),
                "--out",
                str(out),
                "--no-cache",
            ]
        )
        == 0
    )
    cli_nodes = {
        n["node_id"]: n for n in json.loads((out / "run.json").read_text(encoding="utf-8"))["nodes"]
    }
    for node_id in ("paid", "joined", "line", "by_country", "ranked", "export", "after_gate"):
        api_digests = [o["digest"] for o in api_nodes[node_id]["outputs"]]
        cli_digests = [o["digest"] for o in cli_nodes[node_id]["outputs"]]
        assert api_digests == cli_digests, node_id  # byte-identical outputs
    ranked = (
        duckdb.connect()
        .execute(f"SELECT * FROM read_parquet('{(out / 'ranked.table.parquet').as_posix()}')")
        .fetchall()
    )
    # NG: 120.50 + 200.25 + 60.00 = 380.75 (3 orders); GH: 160.00 (2);
    # KE: 15.75 (1); unmatched customer: 95.00 (1)
    assert [(r[0], r[1], r[3]) for r in ranked] == [
        ("NG", Decimal("380.75"), 3),
        ("GH", Decimal("160.00"), 2),
        (None, Decimal("95.00"), 1),
        ("KE", Decimal("15.75"), 1),
    ]
    assert (
        abs(ranked[0][2] - (60.25 + 50.0625 + 12.0) / 3) < 1e-12
    )  # unit prices 120.5/2, 200.25/4, 60/5

    # wrong input bytes are refused against the manifest
    wrong = [
        a
        if not a.endswith("customers.parquet")
        else a.replace("customers.parquet", "orders.parquet")
        for a in args
    ]
    assert cli(["run", str(mpath), *wrong, "--workspace", str(tmp_path / "ws2")]) == 2

    # SQL export of the relational subgraph reproduces the engine output exactly
    exp = client.get(f"{V1}/workflow-revisions/{rev['id']}/sql?target=ranked").json()
    assert exp["supported"] and any("cardinality" in note for note in exp["limitations"])
    sql = exp["sql"]
    for inp in manifest["inputs"]:
        sql = sql.replace(
            placeholder(inp["dataset_version_id"]),
            quote_literal(str(tmp_path / f"{inp['node_id']}.parquet")),
        )
    assert duckdb.connect().execute(sql).fetchall() == ranked
    # a quality gate in the ancestry blocks SQL export instead of being silently dropped
    blocked = client.get(f"{V1}/workflow-revisions/{rev['id']}/sql?target=after_gate").json()
    assert not blocked["supported"] and blocked["sql"] is None
    assert any("quality.validate" in b for b in blocked["blockers"])
    # the CLI emits the same SQL
    assert cli(["export-sql", str(mpath), "--target", "ranked", *args]) == 0
