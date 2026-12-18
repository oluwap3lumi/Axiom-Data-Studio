"""P7.2 reports gate: reports built from real artifacts trace every claim (and every table
cell and chart bar) to an artifact (sha256) and the method that produced it."""

from __future__ import annotations

import csv
import io
import json
from pathlib import Path
from typing import Any

from fastapi.testclient import TestClient

from axiom_api.persistence.models import Artifact, ReportRender
from axiom_api.services.reports import verify
from axiom_api.state import AppState
from axiom_runner.worker import Runner
from tests.conftest import FIXTURES, drain
from tests.integration.test_api_decisions import TEMPLATE
from tests.integration.test_api_workflows import ORDER_TYPES, _import, _project

V1 = "/api/v1"


def _ok(r: Any, status: int = 201) -> Any:
    assert r.status_code == status, r.text
    return r.json()


def _job(client: TestClient, runner: Runner, r: Any) -> dict[str, Any]:
    job = _ok(r, 202)
    drain(runner)
    done = client.get(f"{V1}/jobs/{job['id']}").json()
    assert done["state"] == "succeeded", done
    return done


def _sources(client: TestClient, runner: Runner) -> tuple[str, dict[str, str]]:
    pid = _project(client, "Reports")
    orders = _import(client, runner, pid, FIXTURES / "orders.csv", "orders", types=ORDER_TYPES)
    vid = orders["latest_version"]["id"]
    summary = _job(
        client,
        runner,
        client.post(
            f"{V1}/dataset-versions/{vid}/analysis-runs",
            json={
                "method_id": "desc.summary",
                "config": {
                    "variables": [{"column": "amount"}, {"column": "quantity"}],
                    "group_by": ["status"],
                },
            },
        ),
    )
    dm = _ok(
        client.post(
            f"{V1}/projects/{pid}/decision-models", json={"name": "Mix", "template": TEMPLATE}
        )
    )
    solve = _job(
        client,
        runner,
        client.post(f"{V1}/decision-models/{dm['id']}/runs", json={"config": {"kind": "solve"}}),
    )
    wf = client.post(f"{V1}/projects/{pid}/workflows", json={"name": "Paid by status"}).json()
    doc = {
        "graph": {
            "nodes": [
                {
                    "id": "orders",
                    "type": "dataset.source",
                    "version": 1,
                    "config": {"dataset_version_id": vid},
                },
                {
                    "id": "by_status",
                    "type": "transform.aggregate",
                    "version": 1,
                    "config": {
                        "group_by": ["status"],
                        "aggregations": [
                            {"fn": "sum", "column": "amount", "name": "revenue"},
                            {"fn": "count_rows", "name": "orders"},
                        ],
                    },
                },
            ],
            "edges": [
                {
                    "from_node": "orders",
                    "from_port": "table",
                    "to_node": "by_status",
                    "to_port": "table",
                }
            ],
        }
    }
    rev = client.post(f"{V1}/workflows/{wf['id']}/revisions", json={"document": doc}).json()
    run = _job(client, runner, client.post(f"{V1}/workflow-revisions/{rev['id']}/runs", json={}))
    nodes = {n["node_id"]: n for n in client.get(f"{V1}/runs/{run['run_id']}/nodes").json()}
    return pid, {
        "analysis": summary["result"]["analysis_result_id"],
        "decision": solve["result"]["decision_run_id"],
        "node": nodes["by_status"]["id"],
        "revision": rev["id"],
    }


def test_report_claims_trace_to_artifacts_and_methods(
    client: TestClient, runner: Runner, state: AppState
) -> None:
    pid, ids = _sources(client, runner)
    sources = {
        (s["kind"], s["id"]) for s in client.get(f"{V1}/projects/{pid}/report-sources").json()
    }
    assert {
        ("analysis_result", ids["analysis"]),
        ("decision_run", ids["decision"]),
        ("workflow_output", ids["node"]),
    } <= sources
    definition = {
        "title": "Q4 order review",
        "summary": "Paid orders dominate revenue.",
        "sections": [
            {"kind": "text", "heading": "Context", "body": "Prepared for the weekly review."},
            {
                "kind": "analysis_result",
                "ref_id": ids["analysis"],
                "tables": ["summary"],
                "chart": {"table": "summary", "label_column": "status", "value_column": "mean"},
            },
            {"kind": "decision_run", "ref_id": ids["decision"], "heading": "Recommended mix"},
            {
                "kind": "workflow_output",
                "ref_id": ids["node"],
                "rows": 10,
                "chart": {"table": "x", "label_column": "status", "value_column": "orders"},
            },
        ],
    }
    rep = _ok(client.post(f"{V1}/projects/{pid}/reports", json={"definition": definition}))
    render = _ok(client.post(f"{V1}/reports/{rep['id']}/renders"))
    assert render["evidence"] == 3 and render["claims"] > 10

    doc = client.get(f"{V1}/report-renders/{render['id']}/export", params={"format": "json"}).json()
    ev = {e["id"]: e for e in doc["evidence"]}
    methods = {e["method"].split(" ")[0] for e in ev.values()}
    assert {"desc.summary", "decision", "node"} <= methods
    assert any(e["method"].startswith("node transform.aggregate v1") for e in ev.values())
    for e in ev.values():  # every citation names a real artifact with its current sha256
        with state.sessions() as s:
            art = s.get(Artifact, e["artifact_id"])
            assert art is not None and art.digest == e["sha256"] and art.project_id == pid
    analysis_sec = doc["sections"][1]
    assert analysis_sec["tables"][0]["name"] == "summary" and analysis_sec["chart"]["bars"]
    decision_sec = doc["sections"][2]
    assert (
        next(c for c in decision_sec["claims"] if c["label"] == "Objective value")["value"] == 30.0
    )
    assert doc["sections"][0]["author_text"] is True and "claims" not in doc["sections"][0]

    checked = _ok(client.get(f"{V1}/report-renders/{render['id']}/verify"), 200)
    assert checked["verified"] and checked["failures"] == [] and checked["evidence_checked"] == 3
    assert checked["claims_checked"] >= render["claims"]

    # Any altered claim is caught when the report is checked against its evidence.
    tampered = json.loads(json.dumps(doc))
    tampered["sections"][2]["claims"][0]["value"] = 31.0
    tampered["sections"][3]["tables"][0]["rows"][0][1]["value"] = "0"
    with state.sessions() as s:
        result = verify(s, state.store, tampered)
    assert not result["verified"] and len(result["failures"]) == 2

    html = client.get(f"{V1}/report-renders/{render['id']}/export").text
    assert html.count("<section>") >= 5 and "Evidence" in html and "author text" in html
    assert "<script" not in html.lower() and "<svg role='img'" in html
    for e in ev.values():
        assert e["sha256"] in html and e["artifact_id"] in html
    rows = list(
        csv.DictReader(
            io.StringIO(
                client.get(
                    f"{V1}/report-renders/{render['id']}/export", params={"format": "csv"}
                ).text
            )
        )
    )
    assert rows and all(r["artifact_sha256"].startswith("sha256:") and r["method"] for r in rows)
    assert len(rows) == sum(len(sec.get("claims", [])) for sec in doc["sections"])

    # Renders are immutable: editing the definition creates new renders, old ones still verify.
    definition["title"] = "Q4 order review (v2)"
    _ok(client.post(f"{V1}/reports/{rep['id']}/definition", json={"definition": definition}), 200)
    second = _ok(client.post(f"{V1}/reports/{rep['id']}/renders"))
    assert second["content_sha256"] != render["content_sha256"]
    assert _ok(client.get(f"{V1}/report-renders/{render['id']}/verify"), 200)["verified"]
    with state.sessions() as s:
        assert s.get(ReportRender, render["id"]).definition["title"] == "Q4 order review"  # type: ignore[union-attr]


def test_report_refusals(client: TestClient, runner: Runner, tmp_path: Path) -> None:
    pid, ids = _sources(client, runner)
    other = _project(client, "Other")
    foreign = _ok(
        client.post(
            f"{V1}/projects/{other}/reports",
            json={
                "definition": {
                    "title": "x",
                    "sections": [{"kind": "analysis_result", "ref_id": ids["analysis"]}],
                }
            },
        )
    )
    r = client.post(f"{V1}/reports/{foreign['id']}/renders")
    assert r.status_code == 404  # another project's result cannot be cited
    bad_table = _ok(
        client.post(
            f"{V1}/projects/{pid}/reports",
            json={
                "definition": {
                    "title": "y",
                    "sections": [
                        {"kind": "analysis_result", "ref_id": ids["analysis"], "tables": ["nope"]}
                    ],
                }
            },
        )
    )
    r = client.post(f"{V1}/reports/{bad_table['id']}/renders")
    assert r.status_code == 422 and r.json()["code"] == "invalid_section"
    empty = client.post(
        f"{V1}/projects/{pid}/reports", json={"definition": {"title": "z", "sections": []}}
    )
    assert empty.status_code == 422
