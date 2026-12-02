"""P3.1 through the API + runner, and parity between API, CLI and workflow nodes.

The three interfaces call the same engine ``run_method``; this test proves their results
are identical for the same snapshot and configuration (only run-specific metadata such as
timing and run ids may differ).
"""

from __future__ import annotations

import json
import math
from pathlib import Path
from typing import Any

from fastapi.testclient import TestClient

from axiom_cli.main import main as cli_main
from axiom_runner.worker import Runner
from tests.conftest import FIXTURES, drain
from tests.integration.test_api_workflows import ORDER_TYPES, _import, _project

V1 = "/api/v1"
CONFIG = {
    "variables": [{"column": "amount"}, {"column": "quantity"}],
    "group_by": ["status"],
}


def comparable(env: dict[str, Any]) -> dict[str, Any]:
    """Envelope without run-specific metadata."""
    result = dict(env["result"])
    result.pop("duration_ms")
    return {
        "method": env["method"],
        "status": env["status"],
        "parameters": env["parameters"],
        "population": env["population"],
        "warnings": env["warnings"],
        "digest": env["inputs"][0]["artifact_digest"],
        "result": result,
    }


def _setup(client: TestClient, runner: Runner) -> tuple[str, dict[str, Any]]:
    pid = _project(client, "Stats")
    orders = _import(client, runner, pid, FIXTURES / "orders.csv", "orders", types=ORDER_TYPES)
    return pid, orders


def test_method_registry_endpoint(client: TestClient) -> None:
    methods = {m["id"]: m for m in client.get(f"{V1}/stat-methods").json()}
    assert {
        "desc.summary",
        "desc.frequency",
        "desc.crosstab",
        "desc.missingness",
        "desc.outliers",
    } <= set(methods)
    s = methods["desc.summary"]
    assert s["workflow_node_type"] == "analysis.desc.summary"
    assert s["parameters_schema"]["type"] == "object" and s["assumptions"] and s["references"]
    assert client.get(f"{V1}/stat-methods/desc.outliers").json()["family"] == "descriptive"
    assert client.get(f"{V1}/stat-methods/nope").status_code == 404


def test_analysis_run_end_to_end_and_parity(
    client: TestClient, runner: Runner, tmp_path: Path
) -> None:
    pid, orders = _setup(client, runner)
    version = orders["latest_version"]
    vid = version["id"]

    # invalid requests are rejected before anything is queued
    bad = [
        ({"method_id": "desc.nope", "config": {}}, "unknown_method"),
        (
            {"method_id": "desc.summary", "config": {"variables": [{"column": "zz"}]}},
            "unknown_column",
        ),
        (
            {"method_id": "desc.summary", "config": {"variables": [{"column": "status"}]}},
            "invalid_variable",
        ),
        ({"method_id": "desc.summary", "config": {"variables": []}}, "invalid_config"),
    ]
    for body, code in bad:
        r = client.post(f"{V1}/dataset-versions/{vid}/analysis-runs", json=body)
        assert r.status_code == 422 and r.json()["code"] == code, r.json()

    job = client.post(
        f"{V1}/dataset-versions/{vid}/analysis-runs",
        json={"method_id": "desc.summary", "config": CONFIG},
    )
    assert job.status_code == 202
    drain(runner)
    done = client.get(f"{V1}/jobs/{job.json()['id']}").json()
    assert done["state"] == "succeeded", done
    rid = done["result"]["analysis_result_id"]
    res = client.get(f"{V1}/analysis-results/{rid}").json()
    env = res["envelope"]
    assert res["method_id"] == "desc.summary" and res["status"] == "succeeded"
    assert res["title"] == "Summary statistics: amount, quantity, status"
    assert env["inputs"][0]["artifact_digest"] == version["digest"]
    assert env["provenance"]["run_id"] == done["run_id"]

    # independently known values: paid amounts 120.50, 80, 200.25, 80, 15.75, 95, 60
    summary = next(t for t in env["result"]["tables"] if t["name"] == "summary")
    rows = {(r[0], r[1]): dict(zip(summary["columns"], r, strict=True)) for r in summary["rows"]}
    paid = rows[("paid", "amount")]
    assert paid["n"] == 7 and math.isclose(paid["mean"], 651.5 / 7, rel_tol=1e-12)
    assert paid["median"] == 80.0 and paid["sum"] == 651.5
    refunded = rows[("refunded", "amount")]
    assert refunded["n"] == 1 and refunded["sd"] is None  # undefined, not 0
    mean_est = env["result"]["estimates"]
    assert mean_est == []  # grouped → values in the table

    # history
    hist = client.get(f"{V1}/projects/{pid}/analysis-results", params={"dataset_version_id": vid})
    assert hist.json()["total"] == 1 and hist.json()["items"][0]["id"] == rid

    # CLI parity on the downloaded snapshot with the version's declared schema
    snap = tmp_path / "orders.parquet"
    snap.write_bytes(
        client.get(f"{V1}/artifacts/{version['normalized_artifact']['id']}/download").content
    )
    out = tmp_path / "cli.json"
    code = cli_main(
        [
            "analyze",
            str(snap),
            "--method",
            "desc.summary",
            "--config",
            json.dumps(CONFIG),
            "--schema",
            json.dumps(version["dataset_schema"]),
            "--out",
            str(out),
            "--workspace",
            str(tmp_path / "ws"),
        ]
    )
    assert code == 0
    cli_env = json.loads(out.read_text(encoding="utf-8"))
    assert comparable(cli_env) == comparable(env)

    # workflow node parity
    wf = client.post(f"{V1}/projects/{pid}/workflows", json={"name": "stats"}).json()
    doc = {
        "graph": {
            "nodes": [
                {
                    "id": "orders",
                    "type": "dataset.source",
                    "version": 1,
                    "config": {"dataset_version_id": vid},
                },
                {"id": "summary", "type": "analysis.desc.summary", "version": 1, "config": CONFIG},
            ],
            "edges": [
                {
                    "from_node": "orders",
                    "from_port": "table",
                    "to_node": "summary",
                    "to_port": "table",
                }
            ],
        },
        "layout": {},
    }
    rev = client.post(f"{V1}/workflows/{wf['id']}/revisions", json={"document": doc})
    assert rev.status_code == 201, rev.json()
    wjob = client.post(f"{V1}/workflow-revisions/{rev.json()['id']}/runs", json={}).json()
    drain(runner)
    assert client.get(f"{V1}/jobs/{wjob['id']}").json()["state"] == "succeeded"
    nodes = {n["node_id"]: n for n in client.get(f"{V1}/runs/{wjob['run_id']}/nodes").json()}
    output = nodes["summary"]["outputs"][0]
    assert output["port_type"] == "statistical_result"
    node_env = client.get(f"{V1}/artifacts/{output['artifact_id']}/download").json()
    assert comparable(node_env) == comparable(env)


def test_invalid_workflow_stat_node_is_reported(client: TestClient, runner: Runner) -> None:
    pid, orders = _setup(client, runner)
    doc = {
        "graph": {
            "nodes": [
                {
                    "id": "orders",
                    "type": "dataset.source",
                    "version": 1,
                    "config": {"dataset_version_id": orders["latest_version"]["id"]},
                },
                {
                    "id": "freq",
                    "type": "analysis.desc.crosstab",
                    "version": 1,
                    "config": {"rows": {"column": "amount"}, "columns": {"column": "status"}},
                },
            ],
            "edges": [
                {
                    "from_node": "orders",
                    "from_port": "table",
                    "to_node": "freq",
                    "to_port": "table",
                }
            ],
        },
        "layout": {},
    }
    report = client.post(f"{V1}/projects/{pid}/workflow-validations", json={"document": doc}).json()
    assert not report["valid"]
    assert report["errors"][0]["code"] == "invalid_variable"
    assert report["errors"][0]["node_id"] == "freq"


def test_power_endpoint_and_inferential_registry(client: TestClient) -> None:
    ids = {m["id"] for m in client.get(f"{V1}/stat-methods").json()}
    assert {"test.t_independent", "test.anova_oneway", "test.chi_square", "test.p_adjust"} <= ids
    r = client.post(
        f"{V1}/power-analysis",
        json={"test": "t_two_sample", "solve_for": "n", "effect_size": 0.5, "power": 0.8},
    )
    assert r.status_code == 200 and r.json()["n_required"] == 64
    bad = client.post(f"{V1}/power-analysis", json={"test": "t_two_sample", "solve_for": "n"})
    assert bad.status_code == 422


def test_t_test_through_api_runner(client: TestClient, runner: Runner) -> None:
    _, orders = _setup(client, runner)
    vid = orders["latest_version"]["id"]
    job = client.post(
        f"{V1}/dataset-versions/{vid}/analysis-runs",
        json={
            "method_id": "test.t_independent",
            "config": {
                "outcome": {"column": "quantity"},
                "group_column": "status",
                "groups": ["paid", "refunded"],
            },
        },
    ).json()
    drain(runner)
    done = client.get(f"{V1}/jobs/{job['id']}").json()
    assert done["state"] == "succeeded", done
    env = client.get(f"{V1}/analysis-results/{done['result']['analysis_result_id']}").json()
    # refunded has a single row: Welch's t is undefined, never fabricated
    t = env["envelope"]["result"]["tests"][0]
    assert t["statistic"] is None and "at least 2" in t["undefined_reason"]


def test_advisor_export_and_workflow_conversion(
    client: TestClient, runner: Runner, state: Any
) -> None:
    pid, orders = _setup(client, runner)
    vid = orders["latest_version"]["id"]
    adv = client.post(
        f"{V1}/dataset-versions/{vid}/advisor",
        json={"goal": "compare_groups", "outcome": "quantity", "group": "status"},
    )
    assert adv.status_code == 200, adv.json()
    body = adv.json()
    assert body["recommendations"][0]["method_id"] == "test.t_independent"
    assert body["facts"]["group_levels"] == 2 and body["rules_version"]
    # the advisor never runs anything
    jobs = client.get(f"{V1}/projects/{pid}/jobs").json()["items"]
    assert not any(j["kind"] == "analysis.run" for j in jobs)
    bad = client.post(f"{V1}/dataset-versions/{vid}/advisor", json={"goal": "compare_groups"})
    assert bad.status_code == 422 and bad.json()["code"] == "advisor_missing_role"

    job = client.post(
        f"{V1}/dataset-versions/{vid}/analysis-runs",
        json={"method_id": "desc.summary", "config": CONFIG},
    ).json()
    drain(runner)
    rid = client.get(f"{V1}/jobs/{job['id']}").json()["result"]["analysis_result_id"]

    html = client.get(f"{V1}/analysis-results/{rid}/export", params={"format": "html"})
    assert html.status_code == 200 and html.headers["content-type"].startswith("text/html")
    assert "sandbox" in html.headers["content-security-policy"]
    assert 'filename="axiom-desc-summary-' in html.headers["content-disposition"]
    assert "Summary statistics" in html.text
    csv_resp = client.get(
        f"{V1}/analysis-results/{rid}/export", params={"format": "table_csv", "table": "summary"}
    )
    assert csv_resp.status_code == 200 and csv_resp.text.startswith("status,variable,n,")
    js = client.get(f"{V1}/analysis-results/{rid}/export", params={"format": "json"}).json()
    assert js["method"]["id"] == "desc.summary"
    assert (
        client.get(
            f"{V1}/analysis-results/{rid}/export", params={"format": "table_csv"}
        ).status_code
        == 422
    )
    assert (
        client.get(
            f"{V1}/analysis-results/{rid}/export", params={"format": "table_csv", "table": "../x"}
        ).status_code
        == 422
    )

    wf = client.post(f"{V1}/analysis-results/{rid}/workflow", json={"name": "Summary as workflow"})
    assert wf.status_code == 201, wf.json()
    draft = wf.json()["draft"]["graph"]
    assert [n["type"] for n in draft["nodes"]] == ["dataset.source", "analysis.desc.summary"]
    assert draft["nodes"][0]["config"] == {"dataset_version_id": vid}
    report = client.post(
        f"{V1}/projects/{pid}/workflow-validations", json={"document": wf.json()["draft"]}
    ).json()
    assert report["valid"], report["errors"]
    dup = client.post(f"{V1}/analysis-results/{rid}/workflow", json={"name": "Summary as workflow"})
    assert dup.status_code == 409


def test_project_scoped_analysis_route(client: TestClient, runner: Runner) -> None:
    pid, orders = _setup(client, runner)
    vid = orders["latest_version"]["id"]
    body = {"dataset_version_id": vid, "method_id": "desc.summary", "config": CONFIG}
    job = client.post(f"{V1}/projects/{pid}/analysis-runs", json=body)
    assert job.status_code == 202 and job.json()["kind"] == "analysis.run"
    other = _project(client, "Other project")
    assert client.post(f"{V1}/projects/{other}/analysis-runs", json=body).status_code == 404
