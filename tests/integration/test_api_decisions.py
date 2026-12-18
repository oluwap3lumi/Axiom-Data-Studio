"""P6 gate through the API + runner: model revisions, solves on pinned revisions, a budget
change acting through the solver, sweeps / scenarios / reproducible Monte Carlo, decision
briefs (never recommending an infeasible result; one-way approval) and exports with
provenance; API = CLI for the same model."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from fastapi.testclient import TestClient

from axiom_cli.main import main as cli_main
from axiom_runner.worker import Runner
from tests.conftest import drain
from tests.integration.test_api_workflows import _project

V1 = "/api/v1"
TEMPLATE: dict[str, Any] = {
    "template": "resource_allocation",
    "value_unit": "k$",
    "activities": [
        {"name": "ads", "value": 3, "usage": {"budget": 2}, "max_qty": 10},
        {"name": "events", "value": 5, "usage": {"budget": 4, "staff": 1}, "max_qty": 6},
    ],
    "resources": [
        {"name": "budget", "capacity": 20, "unit": "k$"},
        {"name": "staff", "capacity": 4, "unit": "people"},
    ],
}


def _ok(r: Any, status: int = 201) -> Any:
    assert r.status_code == status, r.text
    return r.json()


def _run(
    client: TestClient, runner: Runner, model_id: str, config: dict[str, Any], **kw: Any
) -> Any:
    job = _ok(
        client.post(f"{V1}/decision-models/{model_id}/runs", json={"config": config, **kw}), 202
    )
    drain(runner)
    done = client.get(f"{V1}/jobs/{job['id']}").json()
    assert done["state"] == "succeeded", done
    return _ok(client.get(f"{V1}/decision-runs/{done['result']['decision_run_id']}"), 200)


def _model(client: TestClient, pid: str, name: str = "Marketing mix", **body: Any) -> Any:
    return _ok(
        client.post(
            f"{V1}/projects/{pid}/decision-models",
            json={"name": name, "template": TEMPLATE, **body},
        )
    )


def test_budget_change_acts_through_the_solver(client: TestClient, runner: Runner) -> None:
    pid = _project(client, "Decisions")
    m = _model(client, pid)
    assert m["current_revision"] == 1 and [c["name"] for c in m["spec"]["constraints"]] == [
        "cap_budget",
        "cap_staff",
    ]
    r1 = _run(client, runner, m["id"], {"kind": "solve"})
    s1 = r1["envelope"]["solve"]
    assert (s1["status"], s1["objective_value"], r1["revision"]) == ("optimal", 30.0, 1)
    assert {c["name"]: c["shadow_price"] for c in s1["constraints"]} == {
        "cap_budget": 1.25,  # ads sit at max_qty: extra budget funds events (5 per 4)
        "cap_staff": 0.0,
    }

    spec = m["spec"]
    spec["constraints"][0]["rhs"] = 40
    m2 = _ok(
        client.post(
            f"{V1}/decision-models/{m['id']}/revisions",
            json={"base_revision": 1, "spec": spec, "note": "budget 40"},
        )
    )
    assert (
        m2["current_revision"] == 2 and m2["revisions"][0]["sha256"] != m2["revisions"][1]["sha256"]
    )
    r2 = _run(client, runner, m["id"], {"kind": "solve"})
    assert (
        r2["envelope"]["solve"]["objective_value"] == 50.0
        and r2["envelope"]["model"]["revision"] == 2
    )
    # Revision 1 is untouched and can still be solved.
    r1b = _run(client, runner, m["id"], {"kind": "solve"}, revision=1)
    assert r1b["envelope"]["solve"]["objective_value"] == 30.0
    assert r1b["envelope"]["model"]["sha256"] == r1["envelope"]["model"]["sha256"]
    stale = client.post(
        f"{V1}/decision-models/{m['id']}/revisions", json={"base_revision": 1, "spec": spec}
    )
    assert stale.status_code == 409

    sweep = _run(
        client,
        runner,
        m["id"],
        {
            "kind": "sweep",
            "sweep": {
                "axis": {"target": "rhs", "constraint": "cap_budget", "value": 0},
                "values": [0, 10, 20, 40, 100],
            },
        },
    )
    assert [p["objective"] for p in sweep["envelope"]["sweep"]] == [0.0, 15.0, 30.0, 50.0, 50.0]
    csv_text = client.get(f"{V1}/decision-runs/{sweep['id']}/export", params={"format": "csv"}).text
    assert (
        csv_text.splitlines()[0] == "value,status,objective,gap" and len(csv_text.splitlines()) == 6
    )


def test_scenarios_and_reproducible_monte_carlo(client: TestClient, runner: Runner) -> None:
    pid = _project(client, "Scenarios")
    m = _model(client, pid)
    sc = _run(
        client,
        runner,
        m["id"],
        {
            "kind": "scenarios",
            "scenarios": [
                {
                    "name": "staff +2",
                    "changes": [{"target": "rhs", "constraint": "cap_staff", "value": 6}],
                },
                {
                    "name": "impossible",
                    "changes": [{"target": "variable_lower", "variable": "events", "value": 5}],
                },
            ],
        },
    )
    rows = {r["name"]: r["result"] for r in sc["envelope"]["scenarios"]}
    assert rows["base"]["objective_value"] == 30.0 and rows["staff +2"]["objective_value"] == 30.0
    assert rows["impossible"]["status"] == "infeasible" and rows["impossible"]["variables"] == []

    mc_cfg = {
        "kind": "monte_carlo",
        "monte_carlo": {
            "samples": 5_000,
            "seed": 9,
            "inputs": [
                {
                    "name": "ads_value",
                    "target": {"target": "objective_coef", "variable": "ads", "value": 0},
                    "distribution": {"kind": "normal", "mean": 3, "sd": 0.5},
                }
            ],
        },
    }
    a = _run(client, runner, m["id"], mc_cfg)
    b = _run(client, runner, m["id"], mc_cfg)
    assert a["envelope"]["monte_carlo"] == b["envelope"]["monte_carlo"] and a["id"] != b["id"]
    mc = a["envelope"]["monte_carlo"]
    assert (
        abs(mc["objective"]["mean"] - 30.0) < 4 * mc["objective"]["mc_se_mean"]
    )  # x_ads = 10, E[coef] = 3


def test_brief_records_feasible_recommendation_and_one_way_approval(
    client: TestClient, runner: Runner
) -> None:
    pid = _project(client, "Briefs")
    m = _model(client, pid)
    good = _run(client, runner, m["id"], {"kind": "solve"}, label="base plan")
    spec = m["spec"]
    spec["variables"][1]["lower"] = 5  # at least 5 events, but staff allows only 4
    _ok(
        client.post(
            f"{V1}/decision-models/{m['id']}/revisions", json={"base_revision": 1, "spec": spec}
        )
    )
    bad = _run(client, runner, m["id"], {"kind": "solve"}, label="forced ads")
    assert bad["status"] == "infeasible"
    mc = _run(
        client,
        runner,
        m["id"],
        {
            "kind": "monte_carlo",
            "monte_carlo": {
                "samples": 1000,
                "inputs": [
                    {
                        "name": "budget",
                        "target": {"target": "rhs", "constraint": "cap_budget", "value": 0},
                        "distribution": {"kind": "uniform", "low": 18, "high": 22},
                    }
                ],
            },
        },
        revision=1,
    )

    url = f"{V1}/decision-models/{m['id']}/briefs"
    refused = client.post(
        url,
        json={"title": "Plan", "problem": "Allocate the budget", "recommended_run_id": bad["id"]},
    )
    assert refused.status_code == 422 and refused.json()["code"] == "not_recommendable"
    foreign = client.post(
        url,
        json={
            "title": "Plan",
            "problem": "x",
            "recommended_run_id": good["id"],
            "evidence": [
                {"kind": "analysis_result", "ref_id": "0" * 8 + "-0000-0000-0000-" + "0" * 12}
            ],
        },
    )
    assert foreign.status_code == 422 and foreign.json()["code"] == "invalid_evidence"

    brief = _ok(
        client.post(
            url,
            json={
                "title": "Q3 marketing plan",
                "problem": "Allocate the Q3 budget across channels.",
                "recommended_run_id": good["id"],
                "alternative_run_ids": [bad["id"]],
                "uncertainty_run_id": mc["id"],
                "risks": ["Event attendance may fall short."],
                "evidence": [
                    {"kind": "decision_run", "ref_id": mc["id"], "note": "budget uncertainty"}
                ],
            },
        )
    )
    c = brief["content"]
    assert brief["status"] == "draft" and c["recommended"]["objective"] == 30.0
    assert c["alternatives"][0]["status"] == "infeasible" and c["alternatives"][0]["decision"] == []
    assert c["uncertainty"]["seed"] == 42 and any(
        v["constraint"] == "cap_budget" for v in c["uncertainty"]["constraint_violation"]
    )
    assert c["model"]["sha256"] == good["envelope"]["model"]["sha256"]
    assert "does not execute anything" in c["statement"]

    decided = _ok(
        client.post(
            f"{V1}/decision-briefs/{brief['id']}/decision",
            json={"decision": "approved", "decided_by": "Dana (CFO)", "note": "Go"},
        ),
        200,
    )
    assert (decided["status"], decided["decided_by"]) == ("approved", "Dana (CFO)") and decided[
        "content_sha256"
    ] == brief["content_sha256"]
    again = client.post(
        f"{V1}/decision-briefs/{brief['id']}/decision",
        json={"decision": "rejected", "decided_by": "x"},
    )
    assert again.status_code == 409 and again.json()["code"] == "brief_already_decided"

    html = client.get(f"{V1}/decision-briefs/{brief['id']}/export")
    assert (
        html.headers["content-security-policy"].startswith("default-src 'none'")
        and "<script" not in html.text.lower()
    )
    for fragment in (
        "Q3 marketing plan",
        good["id"],
        good["envelope"]["model"]["sha256"],
        "Dana (CFO)",
        "not guarantees",
        brief["content_sha256"],
    ):
        assert fragment in html.text

    v2 = _ok(
        client.post(
            url,
            json={
                "title": "Q3 plan v2",
                "problem": "Revised",
                "recommended_run_id": good["id"],
                "supersedes_id": brief["id"],
            },
        )
    )
    _ok(
        client.post(
            f"{V1}/decision-briefs/{v2['id']}/decision",
            json={"decision": "approved", "decided_by": "Dana (CFO)"},
        ),
        200,
    )
    statuses = {b["id"]: b["status"] for b in client.get(url).json()}
    assert statuses == {brief["id"]: "superseded", v2["id"]: "approved"}


def test_refusals_before_queueing(client: TestClient) -> None:
    pid = _project(client, "Refusals")
    m = _model(client, pid)
    bad_axis = client.post(
        f"{V1}/decision-models/{m['id']}/runs",
        json={
            "config": {
                "kind": "sweep",
                "sweep": {
                    "axis": {"target": "rhs", "constraint": "nope", "value": 0},
                    "values": [1, 2],
                },
            }
        },
    )
    assert bad_axis.status_code == 422 and bad_axis.json()["code"] == "unknown_constraint"
    missing = client.post(
        f"{V1}/decision-models/{m['id']}/runs", json={"config": {"kind": "monte_carlo"}}
    )
    assert missing.status_code == 422
    dup = client.post(
        f"{V1}/projects/{pid}/decision-models", json={"name": "marketing MIX", "template": TEMPLATE}
    )
    assert dup.status_code == 409
    bad_tpl = client.post(
        f"{V1}/decision-templates/preview",
        json={
            "template": "resource_allocation",
            "activities": [{"name": "a", "value": 1, "usage": {"ghost": 1}}],
            "resources": [{"name": "budget", "capacity": 1}],
        },
    )
    assert bad_tpl.status_code == 422 and bad_tpl.json()["code"] == "invalid_template"


def test_api_and_cli_solve_identically(client: TestClient, runner: Runner, tmp_path: Path) -> None:
    pid = _project(client, "Parity")
    m = _model(client, pid)
    api = _run(client, runner, m["id"], {"kind": "solve"})["envelope"]
    model_file = tmp_path / "model.json"
    model_file.write_text(json.dumps(m["spec"]), encoding="utf-8")
    out = tmp_path / "run.json"
    assert (
        cli_main(
            [
                "optimize",
                "--model",
                f"@{model_file}",
                "--out",
                str(out),
                "--workspace",
                str(tmp_path / "ws"),
            ]
        )
        == 0
    )
    cli = json.loads(out.read_text(encoding="utf-8"))
    for env in (api, cli):
        env["solve"].pop("runtime_s")
        env.pop("duration_ms")
    assert cli["solve"] == api["solve"] and cli["model"]["sha256"] == api["model"]["sha256"]
