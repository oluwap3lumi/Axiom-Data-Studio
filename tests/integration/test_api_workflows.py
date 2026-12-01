"""P2 gate through the API + runner: revisions, runs, node outputs, lineage, cache, pinning."""

from __future__ import annotations

import csv
import io
from pathlib import Path
from typing import Any

from fastapi.testclient import TestClient

from axiom_runner.worker import Runner
from tests.conftest import FIXTURES, drain

V1 = "/api/v1"
ORDER_TYPES = {
    "order_id": "integer",
    "customer_id": "string",
    "order_date": "date",
    "amount": "decimal",
    "quantity": "integer",
    "status": "string",
}


def _project(client: TestClient, name: str) -> str:
    return str(client.post(f"{V1}/projects", json={"name": name}).json()["id"])


def _import(
    client: TestClient,
    runner: Runner,
    pid: str,
    path: Path,
    name: str,
    *,
    types: dict[str, str] | None = None,
) -> dict[str, Any]:
    up = client.post(
        f"{V1}/projects/{pid}/uploads",
        content=path.read_bytes(),
        headers={"Content-Type": "application/octet-stream", "X-Axiom-Filename": path.name},
    ).json()
    ins = up["inspection"]
    cols = []
    for c in ins["columns"]:
        t = (types or {}).get(c["suggested_name"], c["suggested_type"])
        spec = {"source_index": c["index"], "name": c["suggested_name"], "logical_type": t}
        if t == "decimal":
            spec |= {"precision": 12, "scale": 2, "unit": "USD"}
        cols.append(spec)
    body = {
        "upload_id": up["id"],
        "dataset_name": name,
        "options": {"format": "csv", "dialect": ins["dialect"], "columns": cols},
    }
    job = client.post(f"{V1}/projects/{pid}/datasets/import", json=body).json()
    drain(runner)
    done = client.get(f"{V1}/jobs/{job['id']}").json()
    assert done["state"] == "succeeded", done
    return dict(client.get(f"{V1}/datasets/{done['result']['dataset_id']}").json())


def _document(orders: dict[str, Any], customers: dict[str, Any]) -> dict[str, Any]:
    return {
        "graph": {
            "nodes": [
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
                    "config": {"version_policy": "latest", "dataset_id": customers["id"]},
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
                    "id": "gate",
                    "type": "quality.validate",
                    "version": 1,
                    "config": {
                        "rules": [
                            {"id": "amount_ok", "kind": "range", "columns": ["amount"], "min": 0}
                        ]
                    },
                },
                {
                    "id": "by_segment",
                    "type": "transform.aggregate",
                    "version": 1,
                    "config": {
                        "group_by": ["segment"],
                        "aggregations": [
                            {"fn": "sum", "column": "amount", "name": "revenue"},
                            {"fn": "count_rows", "name": "orders"},
                        ],
                    },
                },
                {"id": "export", "type": "export.file", "version": 1, "config": {"format": "csv"}},
            ],
            "edges": [
                {
                    "from_node": "orders",
                    "from_port": "table",
                    "to_node": "paid",
                    "to_port": "table",
                },
                {"from_node": "paid", "from_port": "table", "to_node": "joined", "to_port": "left"},
                {
                    "from_node": "customers",
                    "from_port": "table",
                    "to_node": "joined",
                    "to_port": "right",
                },
                {
                    "from_node": "joined",
                    "from_port": "table",
                    "to_node": "gate",
                    "to_port": "table",
                },
                {
                    "from_node": "gate",
                    "from_port": "table",
                    "to_node": "by_segment",
                    "to_port": "table",
                },
                {
                    "from_node": "by_segment",
                    "from_port": "table",
                    "to_node": "export",
                    "to_port": "table",
                },
            ],
        },
        "layout": {"orders": {"x": 0, "y": 0}, "customers": {"x": 0, "y": 160}},
    }


def test_workflow_gate_end_to_end(client: TestClient, runner: Runner) -> None:
    pid = _project(client, "Workflows")
    orders = _import(client, runner, pid, FIXTURES / "orders.csv", "orders", types=ORDER_TYPES)
    customers = _import(client, runner, pid, FIXTURES / "customers.csv", "customers")

    types = client.get(f"{V1}/node-types").json()
    assert {"dataset.source", "transform.join", "quality.validate", "export.file"} <= {
        t["type"] for t in types
    }
    join_type = next(t for t in types if t["type"] == "transform.join")
    assert "expect" in join_type["config_schema"]["properties"]

    wf = client.post(f"{V1}/projects/{pid}/workflows", json={"name": "Revenue by segment"}).json()
    doc = _document(orders, customers)
    assert (
        client.post(f"{V1}/workflows/{wf['id']}/draft", json={"document": doc}).status_code == 200
    )
    report = client.post(f"{V1}/projects/{pid}/workflow-validations", json={"document": doc}).json()
    assert report["valid"], report["errors"]
    seg_cols = [c["name"] for c in report["schemas"]["by_segment"]["table"]["columns"]]
    assert seg_cols == ["segment", "revenue", "orders"]

    rev = client.post(f"{V1}/workflows/{wf['id']}/revisions", json={"document": doc})
    assert rev.status_code == 201 and rev.json()["version_number"] == 1
    again = client.post(f"{V1}/workflows/{wf['id']}/revisions", json={"document": doc})
    assert again.status_code == 200 and again.json()["created"] is False  # idempotent
    rev_id = rev.json()["id"]

    job = client.post(f"{V1}/workflow-revisions/{rev_id}/runs", json={"use_cache": True}).json()
    run = client.get(f"{V1}/runs/{job['run_id']}").json()
    sources = run["input_manifest"]["sources"]
    assert sources["customers"]["policy"] == "latest"
    assert (
        sources["customers"]["dataset_version_id"] == customers["latest_version"]["id"]
    )  # pinned once
    drain(runner)
    done = client.get(f"{V1}/jobs/{job['id']}").json()
    assert done["state"] == "succeeded", done

    nodes = {n["node_id"]: n for n in client.get(f"{V1}/runs/{job['run_id']}/nodes").json()}
    assert all(n["status"] == "succeeded" for n in nodes.values())
    assert nodes["joined"]["diagnostics"]["left_rows_unmatched"] == 1
    seg = nodes["by_segment"]
    prev = client.get(f"{V1}/node-runs/{seg['id']}/outputs/table/preview").json()
    assert prev["rows"] == [["Retail", "396.50", 4], ["Wholesale", "160.00", 2], [None, "95.00", 1]]
    export = nodes["export"]["outputs"][0]
    text = client.get(f"{V1}/artifacts/{export['artifact_id']}/download").text
    assert list(csv.reader(io.StringIO(text)))[1:] == [
        ["Retail", "396.50", "4"],
        ["Wholesale", "160.00", "2"],
        ["", "95.00", "1"],
    ]

    # lineage: orders snapshot -> ... -> exported file
    lin = client.get(f"{V1}/dataset-versions/{orders['latest_version']['id']}/lineage").json()
    reached = {link["output_artifact_id"] for link in lin["links"]}
    assert export["artifact_id"] in reached
    assert {link["node_id"] for link in lin["links"]} >= {"paid", "joined", "by_segment", "export"}

    # cache replay: second run hits cache for deterministic nodes; export re-runs
    job2 = client.post(f"{V1}/workflow-revisions/{rev_id}/runs", json={}).json()
    drain(runner)
    nodes2 = {n["node_id"]: n for n in client.get(f"{V1}/runs/{job2['run_id']}/nodes").json()}
    assert nodes2["by_segment"]["cache_hit"] and nodes2["joined"]["cache_hit"]
    assert not nodes2["export"]["cache_hit"]
    assert nodes2["by_segment"]["outputs"][0]["digest"] == seg["outputs"][0]["digest"]
    job3 = client.post(f"{V1}/workflow-revisions/{rev_id}/runs", json={"use_cache": False}).json()
    drain(runner)
    nodes3 = {n["node_id"]: n for n in client.get(f"{V1}/runs/{job3['run_id']}/nodes").json()}
    assert not nodes3["by_segment"]["cache_hit"]
    assert (
        nodes3["by_segment"]["outputs"][0]["digest"] == seg["outputs"][0]["digest"]
    )  # deterministic


def test_invalid_documents_and_failed_runs(
    client: TestClient, runner: Runner, tmp_path: Path
) -> None:
    pid = _project(client, "Bad")
    orders = _import(client, runner, pid, FIXTURES / "orders.csv", "orders", types=ORDER_TYPES)
    wf = client.post(f"{V1}/projects/{pid}/workflows", json={"name": "w"}).json()
    src = {
        "id": "o",
        "type": "dataset.source",
        "version": 1,
        "config": {"dataset_version_id": orders["latest_version"]["id"]},
    }
    cyc = {
        "graph": {
            "nodes": [
                src,
                {
                    "id": "a",
                    "type": "transform.sort",
                    "version": 1,
                    "config": {"keys": [{"column": "amount"}]},
                },
                {
                    "id": "b",
                    "type": "transform.sort",
                    "version": 1,
                    "config": {"keys": [{"column": "amount"}]},
                },
            ],
            "edges": [
                {"from_node": "a", "from_port": "table", "to_node": "b", "to_port": "table"},
                {"from_node": "b", "from_port": "table", "to_node": "a", "to_port": "table"},
            ],
        }
    }
    r = client.post(f"{V1}/workflows/{wf['id']}/revisions", json={"document": cyc})
    assert r.status_code == 422 and {e["code"] for e in r.json()["details"]["errors"]} == {"cycle"}

    # a source from another project is rejected
    other = _project(client, "Other")
    other_orders = _import(client, runner, other, FIXTURES / "orders.csv", "orders")
    foreign = {
        "graph": {
            "nodes": [
                {**src, "config": {"dataset_version_id": other_orders["latest_version"]["id"]}}
            ],
            "edges": [],
        }
    }
    rep = client.post(
        f"{V1}/projects/{pid}/workflow-validations", json={"document": foreign}
    ).json()
    assert not rep["valid"] and rep["errors"][0]["code"] == "dataset_version_not_found"

    # failing node -> job failed with node evidence; descendants skipped
    bad = {
        "graph": {
            "nodes": [
                src,
                {
                    "id": "cast",
                    "type": "transform.cast",
                    "version": 1,
                    "config": {"casts": [{"column": "status", "logical_type": "integer"}]},
                },
                {
                    "id": "after",
                    "type": "transform.select",
                    "version": 1,
                    "config": {"columns": ["status"]},
                },
            ],
            "edges": [
                {"from_node": "o", "from_port": "table", "to_node": "cast", "to_port": "table"},
                {"from_node": "cast", "from_port": "table", "to_node": "after", "to_port": "table"},
            ],
        }
    }
    rev = client.post(f"{V1}/workflows/{wf['id']}/revisions", json={"document": bad}).json()
    job = client.post(f"{V1}/workflow-revisions/{rev['id']}/runs", json={}).json()
    drain(runner)
    done = client.get(f"{V1}/jobs/{job['id']}").json()
    assert done["state"] == "failed" and done["error_code"] == "workflow_failed"
    assert done["error_details"]["failed_nodes"] == ["cast"]
    nodes = {n["node_id"]: n for n in client.get(f"{V1}/runs/{job['run_id']}/nodes").json()}
    assert nodes["cast"]["error_code"] == "cast_failed" and nodes["after"]["status"] == "skipped"

    # cancel a queued workflow run
    job2 = client.post(f"{V1}/workflow-revisions/{rev['id']}/runs", json={}).json()
    assert client.post(f"{V1}/jobs/{job2['id']}/cancel").json()["state"] == "cancelled"
    assert client.get(f"{V1}/workflows/00000000-0000-4000-8000-000000000000").status_code == 404


def test_restart_interrupts_unfinished_workflow_nodes(
    client: TestClient, runner: Runner, state: Any
) -> None:
    """Simulate a runner crash mid-workflow: claim the job, then recover after lease expiry."""
    import datetime as dt

    from axiom_api import jobs as jobq
    from axiom_api.persistence.db import session_scope, utcnow
    from axiom_api.persistence.models import NodeRun

    pid = _project(client, "Crash")
    orders = _import(client, runner, pid, FIXTURES / "orders.csv", "orders", types=ORDER_TYPES)
    wf = client.post(f"{V1}/projects/{pid}/workflows", json={"name": "w"}).json()
    doc = {
        "graph": {
            "nodes": [
                {
                    "id": "o",
                    "type": "dataset.source",
                    "version": 1,
                    "config": {"dataset_version_id": orders["latest_version"]["id"]},
                },
                {
                    "id": "s",
                    "type": "transform.select",
                    "version": 1,
                    "config": {"columns": ["status"]},
                },
            ],
            "edges": [{"from_node": "o", "from_port": "table", "to_node": "s", "to_port": "table"}],
        }
    }
    rev = client.post(f"{V1}/workflows/{wf['id']}/revisions", json={"document": doc}).json()
    job = client.post(f"{V1}/workflow-revisions/{rev['id']}/runs", json={}).json()
    with session_scope(state.sessions) as s:
        claimed = jobq.claim_next(s, owner="crashed-runner", lease_seconds=1)
        assert claimed is not None and claimed.id == job["id"]
        s.add(
            NodeRun(
                run_id=claimed.run_id,
                node_id="o",
                node_type="dataset.source",
                node_version=1,
                status="succeeded",
                position=0,
            )
        )
        s.add(
            NodeRun(
                run_id=claimed.run_id,
                node_id="s",
                node_type="transform.select",
                node_version=1,
                status="running",
                position=1,
            )
        )
    with session_scope(state.sessions) as s:
        assert jobq.recover_stale(s, now=utcnow() + dt.timedelta(seconds=5)) == [job["id"]]
    assert client.get(f"{V1}/jobs/{job['id']}").json()["state"] == "interrupted"
    nodes = {
        n["node_id"]: n["status"] for n in client.get(f"{V1}/runs/{job['run_id']}/nodes").json()
    }
    assert nodes == {"o": "succeeded", "s": "interrupted"}
    retry = client.post(f"{V1}/jobs/{job['id']}/retry").json()
    drain(runner)
    assert client.get(f"{V1}/jobs/{retry['id']}").json()["state"] == "succeeded"


def test_sql_workspace_api(client: TestClient, runner: Runner) -> None:
    pid = _project(client, "SQL")
    orders = _import(client, runner, pid, FIXTURES / "orders.csv", "orders", types=ORDER_TYPES)
    vid = orders["latest_version"]["id"]
    ok = client.post(
        f"{V1}/projects/{pid}/query-runs",
        json={
            "sql": "SELECT status, count(*) AS n, sum(amount) AS total FROM o GROUP BY status "
            "ORDER BY status",
            "tables": [{"alias": "o", "dataset_version_id": vid}],
        },
    )
    assert ok.status_code == 200, ok.text
    body = ok.json()
    assert body["rows"] == [["paid", 7, "651.50"], ["refunded", 1, "45.25"]]
    run = client.get(f"{V1}/runs/{body['run_id']}").json()
    assert run["kind"] == "sql.query" and run["status"] == "succeeded"
    assert run["input_manifest"]["tables"]["o"]["digest"] == orders["latest_version"]["digest"]

    bad = client.post(
        f"{V1}/projects/{pid}/query-runs",
        json={
            "sql": "SELECT * FROM read_csv('C:/Windows/win.ini')",
            "tables": [{"alias": "o", "dataset_version_id": vid}],
        },
    )
    assert bad.status_code == 422 and bad.json()["code"] == "sql_rejected"
    failed_run = client.get(f"{V1}/runs/{bad.json()['details']['run_id']}").json()
    assert failed_run["status"] == "failed" and failed_run["error_code"] == "sql_rejected"
    other = _project(client, "Other SQL")
    foreign = client.post(
        f"{V1}/projects/{other}/query-runs",
        json={
            "sql": "SELECT 1 FROM o",
            "tables": [{"alias": "o", "dataset_version_id": vid}],
        },
    )
    assert foreign.status_code == 404
    assert (
        client.post(
            f"{V1}/projects/{pid}/query-runs",
            json={
                "sql": "SELECT 1",
                "tables": [{"alias": "Bad-Alias", "dataset_version_id": vid}],
            },
        ).status_code
        == 422
    )
