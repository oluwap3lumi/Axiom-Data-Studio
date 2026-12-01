"""API integration for the P1 gate: XLSX/Parquet uploads, quality, exports, scatter, sampling."""

from __future__ import annotations

import csv
import io
import os
import time
from pathlib import Path
from typing import Any

from fastapi.testclient import TestClient

from axiom_api.persistence.db import session_scope
from axiom_api.services.maintenance import cleanup_stale_staging, find_orphan_blobs
from axiom_api.state import AppState
from axiom_runner.worker import Runner
from tests.conftest import FIXTURES, drain
from tests.fixture_builders import write_golden_parquet, write_golden_xlsx

V1 = "/api/v1"


def _project(client: TestClient, name: str = "Gate") -> str:
    r = client.post(f"{V1}/projects", json={"name": name})
    assert r.status_code == 201
    return str(r.json()["id"])


def _upload(client: TestClient, pid: str, path: Path) -> dict[str, Any]:
    r = client.post(
        f"{V1}/projects/{pid}/uploads",
        content=path.read_bytes(),
        headers={"Content-Type": "application/octet-stream", "X-Axiom-Filename": path.name},
    )
    assert r.status_code == 201, r.text
    return dict(r.json())


def _import(
    client: TestClient, runner: Runner, pid: str, upload: dict[str, Any], name: str
) -> dict[str, Any]:
    ins = upload["inspection"]
    body = {
        "upload_id": upload["id"],
        "dataset_name": name,
        "options": {
            "format": ins["format"],
            "dialect": ins["dialect"],
            "xlsx": ins["xlsx"],
            "columns": [
                {
                    "source_index": c["index"],
                    "name": c["suggested_name"],
                    "logical_type": c["suggested_type"],
                }
                for c in ins["columns"]
            ],
        },
    }
    job = client.post(f"{V1}/projects/{pid}/datasets/import", json=body)
    assert job.status_code == 202, job.text
    drain(runner)
    done = client.get(f"{V1}/jobs/{job.json()['id']}").json()
    assert done["state"] == "succeeded", done
    return dict(client.get(f"{V1}/dataset-versions/{done['result']['dataset_version_id']}").json())


def test_xlsx_and_parquet_imports_match_csv(
    client: TestClient, runner: Runner, tmp_path: Path
) -> None:
    pid = _project(client)
    xlsx = _upload(client, pid, write_golden_xlsx(tmp_path / "orders.xlsx"))
    assert xlsx["source_format"] == "xlsx" and xlsx["inspection"]["sheets"] == ["Orders", "Notes"]
    pq = _upload(client, pid, write_golden_parquet(tmp_path / "orders.parquet"))
    assert pq["source_format"] == "parquet" and pq["inspection"]["total_rows"] == 8
    csv_up = _upload(client, pid, FIXTURES / "orders_golden.csv")
    versions = {
        "csv": _import(client, runner, pid, csv_up, "from csv"),
        "xlsx": _import(client, runner, pid, xlsx, "from xlsx"),
        "parquet": _import(client, runner, pid, pq, "from parquet"),
    }
    previews = {
        k: client.get(f"{V1}/dataset-versions/{v['id']}/preview?limit=100").json()["rows"]
        for k, v in versions.items()
    }
    assert previews["xlsx"] == previews["csv"] == previews["parquet"]
    assert {v["source_format"] for v in versions.values()} == {"csv", "xlsx", "parquet"}
    profiles = {
        k: client.get(f"{V1}/dataset-versions/{v['id']}/profile").json()["envelope"]["result"]
        for k, v in versions.items()
    }
    assert profiles["xlsx"] == profiles["csv"] == profiles["parquet"]
    # re-inspect a worksheet with an explicit sheet selection; mismatched options rejected
    r = client.post(f"{V1}/uploads/{xlsx['id']}/inspect", json={"xlsx": {"sheet": "Notes"}})
    assert r.status_code == 200 and r.json()["xlsx"]["sheet"] == "Notes"
    bad = client.post(f"{V1}/uploads/{xlsx['id']}/inspect", json={"dialect": {"delimiter": ";"}})
    assert bad.status_code == 422 and bad.json()["code"] == "options_format_mismatch"


def test_profile_exports_quality_and_scatter(client: TestClient, runner: Runner) -> None:
    pid = _project(client)
    v = _import(client, runner, pid, _upload(client, pid, FIXTURES / "orders_golden.csv"), "orders")
    prof = client.get(f"{V1}/dataset-versions/{v['id']}/profile").json()
    csv_text = client.get(f"{V1}/artifacts/{prof['csv_artifact']['id']}/download").text
    rows = {r["column"]: r for r in csv.DictReader(io.StringIO(csv_text))}
    assert rows["amount"]["null_count"] == "1" and rows["amount"]["p75"] == "160.375"
    html = client.get(f"{V1}/artifacts/{prof['html_artifact']['id']}/download")
    assert html.headers["content-type"].startswith("text/html")
    assert "sandbox" in html.headers["content-security-policy"] and "<script" not in html.text
    assert "Duplicate rows (profiled): 1" in html.text

    rules = {
        "rules": [
            {"id": "amount_present", "kind": "not_null", "columns": ["amount"]},
            {"id": "order_unique", "kind": "unique", "columns": ["order_id"]},
            {"id": "amount_range", "kind": "range", "columns": ["amount"], "min": 0, "max": 150},
        ]
    }
    assert (
        client.get(f"{V1}/dataset-versions/{v['id']}/quality").json()["code"] == "quality_not_found"
    )
    bad = client.post(
        f"{V1}/dataset-versions/{v['id']}/quality-runs",
        json={"rules": [{"id": "x", "kind": "not_null", "columns": ["nope"]}]},
    )
    assert bad.status_code == 422 and bad.json()["code"] == "invalid_rule"
    job = client.post(f"{V1}/dataset-versions/{v['id']}/quality-runs", json=rules)
    assert job.status_code == 202
    drain(runner)
    q = client.get(f"{V1}/dataset-versions/{v['id']}/quality").json()
    res = {r["rule_id"]: r for r in q["envelope"]["result"]["results"]}
    assert (
        res["amount_present"]["n_failed"],
        res["order_unique"]["n_failed"],
        res["amount_range"]["n_failed"],
    ) == (1, 2, 2)
    assert res["import_type_conformance"]["status"] == "passed"
    qcsv = client.get(f"{V1}/artifacts/{q['csv_artifact']['id']}/download").text
    assert "order_unique" in qcsv

    sc = client.get(f"{V1}/dataset-versions/{v['id']}/scatter?x=amount&y=quantity").json()
    assert sc["n_pairs"] == 6 and len(sc["points"]) == 6 and sc["sampled"] is False
    assert (
        client.get(f"{V1}/dataset-versions/{v['id']}/scatter?x=region&y=amount").status_code == 422
    )
    assert (
        client.get(
            f"{V1}/dataset-versions/{v['id']}/scatter?x=amount&y=quantity&max_points=0"
        ).status_code
        == 422
    )


def test_sampled_profile_via_api(client: TestClient, runner: Runner) -> None:
    pid = _project(client)
    v = _import(client, runner, pid, _upload(client, pid, FIXTURES / "orders_golden.csv"), "o")
    r = client.post(
        f"{V1}/dataset-versions/{v['id']}/profile-runs",
        json={"mode": "sample", "sample_size": 1000, "seed": 3},
    )
    assert r.status_code == 202
    drain(runner)
    env = client.get(f"{V1}/dataset-versions/{v['id']}/profile").json()["envelope"]
    # 8 rows <= sample size: exact profile with an explicit notice, never a fake "sample"
    assert env["population"]["exact"] is True
    assert any(w["code"] == "sample_not_needed" for w in env["warnings"])


def test_maintenance_cleans_staging_and_reports_orphans(state: AppState) -> None:
    old = state.store.new_staging_dir()
    (old / "x.tmp").write_text("scratch", encoding="utf-8")
    past = time.time() - 3 * 24 * 3600
    os.utime(old, (past, past))
    fresh = state.store.new_staging_dir()
    assert cleanup_stale_staging(state.store) == 1
    assert not old.exists() and fresh.exists()
    staged = fresh / "orphan.bin"
    staged.write_bytes(b"crash between blob commit and metadata")
    blob = state.store.commit_file(staged)
    with session_scope(state.sessions) as s:
        report = find_orphan_blobs(s, state.store)
    assert report.orphan_count == 1 and report.sample_locators == [blob.locator]
    assert state.store.resolve(blob.locator).exists()  # reported, never deleted
