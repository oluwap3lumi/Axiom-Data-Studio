"""P7.1 gate: export a workflow, re-import it into a clean workspace with the approved
fixtures, run the exported Python script and notebook in the locked environment, and compare
their outputs with the app's; supported SQL must match the engine and unsupported nodes are
flagged. The notebook is executed by running its code cells, in order, in a fresh Python
process (Axiom never executes notebooks; this test checks what a user would run)."""

from __future__ import annotations

import ast
import io
import json
import subprocess
import sys
import zipfile
from collections.abc import Iterator
from dataclasses import replace
from pathlib import Path
from typing import Any

import duckdb
import pytest
from fastapi.testclient import TestClient

from axiom_api.main import create_app
from axiom_api.settings import Settings
from axiom_api.state import AppState
from axiom_cli.main import main as cli_main
from axiom_engine.compiler.bundle import build_bundle
from axiom_engine.compiler.manifest import PortableManifest
from axiom_runner.worker import Runner
from tests.conftest import FIXTURES, TOKEN, drain
from tests.integration.test_api_workflows import ORDER_TYPES, _import, _project

V1 = "/api/v1"
pytestmark = pytest.mark.timeout(600)
ROOT = Path(__file__).resolve().parents[2]


def _graph(orders_vid: str, customers_vid: str) -> dict[str, Any]:
    def n(id_: str, type_: str, config: dict[str, Any]) -> dict[str, Any]:
        return {"id": id_, "type": type_, "version": 1, "config": config}

    def e(a: str, b: str, port: str = "table") -> dict[str, Any]:
        return {"from_node": a, "from_port": "table", "to_node": b, "to_port": port}

    return {
        "graph": {
            "nodes": [
                n("orders", "dataset.source", {"dataset_version_id": orders_vid}),
                n("customers", "dataset.source", {"dataset_version_id": customers_vid}),
                n(
                    "paid",
                    "transform.filter",
                    {"predicates": [{"column": "status", "op": "eq", "value": "paid"}]},
                ),
                n(
                    "joined",
                    "transform.join",
                    {
                        "how": "left",
                        "keys": [{"left": "customer_id", "right": "customer_id"}],
                        "expect": "many_to_one",
                    },
                ),
                n(
                    "by_segment",
                    "transform.aggregate",
                    {
                        "group_by": ["segment"],
                        "aggregations": [
                            {"fn": "sum", "column": "amount", "name": "revenue"},
                            {"fn": "count_rows", "name": "orders"},
                        ],
                    },
                ),
                n(
                    "amount_summary",
                    "analysis.desc.summary",
                    {"variables": [{"column": "amount"}, {"column": "quantity"}]},
                ),
            ],
            "edges": [
                e("orders", "paid"),
                e("paid", "joined", "left"),
                e("customers", "joined", "right"),
                e("joined", "by_segment"),
                e("paid", "amount_summary"),
            ],
        }
    }


def _workspace(
    client: TestClient, runner: Runner, name: str
) -> tuple[str, dict[str, Any], dict[str, Any]]:
    pid = _project(client, name)
    orders = _import(client, runner, pid, FIXTURES / "orders.csv", "orders", types=ORDER_TYPES)
    customers = _import(client, runner, pid, FIXTURES / "customers.csv", "customers")
    return pid, orders, customers


def _run_revision(client: TestClient, runner: Runner, rev_id: str) -> dict[str, Any]:
    job = client.post(f"{V1}/workflow-revisions/{rev_id}/runs", json={}).json()
    drain(runner)
    assert client.get(f"{V1}/jobs/{job['id']}").json()["state"] == "succeeded"
    return {n["node_id"]: n for n in client.get(f"{V1}/runs/{job['run_id']}/nodes").json()}


def _rows(path: Path) -> list[tuple[Any, ...]]:
    return duckdb.connect().execute(f"SELECT * FROM read_parquet('{path.as_posix()}')").fetchall()


def _download_rows(client: TestClient, node: dict[str, Any], to: Path) -> list[tuple[Any, ...]]:
    to.write_bytes(
        client.get(f"{V1}/artifacts/{node['outputs'][0]['artifact_id']}/download").content
    )
    return _rows(to)


@pytest.fixture
def clean(settings: Settings, tmp_path: Path) -> Iterator[tuple[TestClient, Runner]]:
    """A second, empty workspace (separate home, database and artifact store)."""
    s2 = replace(settings, home=tmp_path / "clean_home")
    st2 = AppState.build(s2)
    with TestClient(create_app(s2, st2), headers={"Authorization": f"Bearer {TOKEN}"}) as c:
        yield c, Runner(st2)


def test_export_reimport_and_run_python_notebook_sql(
    client: TestClient,
    runner: Runner,
    state: AppState,
    clean: tuple[TestClient, Runner],
    tmp_path: Path,
) -> None:
    pid, orders, customers = _workspace(client, runner, "Export source")
    wf = client.post(f"{V1}/projects/{pid}/workflows", json={"name": "Revenue"}).json()
    rev = client.post(
        f"{V1}/workflows/{wf['id']}/revisions",
        json={
            "document": _graph(orders["latest_version"]["id"], customers["latest_version"]["id"])
        },
    ).json()
    app_nodes = _run_revision(client, runner, rev["id"])
    app_seg = _download_rows(client, app_nodes["by_segment"], tmp_path / "app_seg.parquet")
    app_summary = client.get(
        f"{V1}/artifacts/{app_nodes['amount_summary']['outputs'][0]['artifact_id']}/download"
    ).json()

    # --- export (no data by default; data only on opt-in)
    plain = client.post(f"{V1}/workflow-revisions/{rev['id']}/exports", json={})
    assert plain.status_code == 200 and plain.headers["content-type"] == "application/zip"
    names = set(zipfile.ZipFile(io.BytesIO(plain.content)).namelist())
    assert {
        "run.py",
        "workflow.ipynb",
        "workflow.manifest.json",
        "capabilities.json",
        "requirements.txt",
        "README.md",
    } <= names
    assert not any(n.startswith("data/") for n in names)
    full = client.post(
        f"{V1}/workflow-revisions/{rev['id']}/exports", json={"include_data": True}
    ).content
    bundle_dir = tmp_path / "bundle"
    zipfile.ZipFile(io.BytesIO(full)).extractall(bundle_dir)
    caps = {
        c["node_id"]: c
        for c in json.loads((bundle_dir / "capabilities.json").read_text(encoding="utf-8"))["nodes"]
    }
    assert {k for k, c in caps.items() if c["sql"]["supported"]} == {"paid", "joined", "by_segment"}
    assert (
        not caps["amount_summary"]["sql"]["supported"] and caps["amount_summary"]["sql"]["blockers"]
    )
    assert "amount_summary" in (bundle_dir / "README.md").read_text(encoding="utf-8")
    reqs = (bundle_dir / "requirements.txt").read_text(encoding="utf-8")
    assert "duckdb==" in reqs and "scipy==" in reqs and "fastapi" not in reqs

    # --- run.py in the locked environment, as a fresh process
    out_py = tmp_path / "out_py"
    proc = subprocess.run(
        [sys.executable, "run.py", "--out", str(out_py)],
        cwd=bundle_dir,
        capture_output=True,
        text=True,
        timeout=300,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr[-2000:]
    assert _rows(out_py / "by_segment.table.parquet") == app_seg
    py_summary = json.loads((out_py / "amount_summary.result.json").read_text(encoding="utf-8"))
    assert py_summary["result"]["tables"] == app_summary["result"]["tables"]

    # --- notebook: its code cells, in order, in a fresh process
    nb = json.loads((bundle_dir / "workflow.ipynb").read_text(encoding="utf-8"))
    code = "\n\n".join("".join(c["source"]) for c in nb["cells"] if c["cell_type"] == "code")
    code = code.replace("result.preview()", "print(result.status, type(result.preview()).__name__)")
    script = bundle_dir / "_notebook_as_script.py"
    script.write_text(code, encoding="utf-8")
    proc = subprocess.run(
        [sys.executable, script.name],
        cwd=bundle_dir,
        capture_output=True,
        text=True,
        timeout=300,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr[-2000:]
    assert proc.stdout.count("succeeded") == 6
    assert _rows(bundle_dir / "outputs" / "by_segment.table.parquet") == app_seg

    # --- SQL for the supported subgraph equals the engine's output
    sql = (bundle_dir / "queries" / "by_segment.sql").read_text(encoding="utf-8")
    con = duckdb.connect()
    con.execute(f"SET file_search_path = '{bundle_dir.as_posix()}'")
    sql_rows = sorted(con.execute(sql).fetchall(), key=repr)
    assert sql_rows == sorted(app_seg, key=repr)

    # --- re-import into a clean workspace with the approved fixtures
    c2, r2 = clean
    pid2, orders2, customers2 = _workspace(c2, r2, "Clean")
    manifest = client.get(f"{V1}/workflow-revisions/{rev['id']}/manifest").json()
    pinned = {i["node_id"]: i["dataset_version_id"] for i in manifest["inputs"]}
    mapping = {
        pinned["orders"]: orders2["latest_version"]["id"],
        pinned["customers"]: customers2["latest_version"]["id"],
    }
    imported = c2.post(
        f"{V1}/projects/{pid2}/workflow-imports",
        json={"manifest": manifest, "name": "Revenue (imported)", "inputs": mapping},
    )
    assert imported.status_code == 201, imported.text  # same fixtures ⇒ same normalized sha256
    w2 = imported.json()
    assert (
        w2["latest_revision"]["version_number"] == 1
        and "Imported from portable manifest" in w2["description"]
    )
    nodes2 = _run_revision(c2, r2, w2["latest_revision"]["id"])
    assert (
        nodes2["by_segment"]["outputs"][0]["digest"]
        == app_nodes["by_segment"]["outputs"][0]["digest"]
    )

    bad = c2.post(
        f"{V1}/projects/{pid2}/workflow-imports",
        json={
            "manifest": manifest,
            "name": "x",
            "inputs": {
                pinned["orders"]: customers2["latest_version"]["id"],
                pinned["customers"]: customers2["latest_version"]["id"],
            },
        },
    )
    assert bad.status_code == 422 and bad.json()["code"] == "input_digest_mismatch"
    partial = c2.post(
        f"{V1}/projects/{pid2}/workflow-imports",
        json={
            "manifest": manifest,
            "name": "y",
            "inputs": {pinned["orders"]: orders2["latest_version"]["id"]},
        },
    )
    assert partial.status_code == 422 and partial.json()["code"] == "input_mapping_incomplete"

    # --- CLI export of the same manifest gives the same files (except the data opt-in)
    mpath = tmp_path / "manifest.json"
    mpath.write_text(json.dumps(manifest), encoding="utf-8")
    cli_dir = tmp_path / "cli_bundle"
    assert cli_main(["export", str(mpath), "--out", str(cli_dir)]) == 0
    for name in ("run.py", "workflow.ipynb", "capabilities.json", "requirements.txt"):
        assert (cli_dir / name).read_bytes() == zipfile.ZipFile(io.BytesIO(plain.content)).read(
            name
        ), name


def _manifest(name: str, config_value: str) -> PortableManifest:
    schema = {
        "columns": [
            {"name": "status", "logical_type": "string"},
            {"name": "amount", "logical_type": "float"},
        ]
    }
    return PortableManifest.model_validate(
        {
            "workflow_name": name,
            "revision_id": "r",
            "version_number": 1,
            "graph_digest": "sha256:" + "0" * 64,
            "resolved_graph": {
                "nodes": [
                    {
                        "id": "src",
                        "type": "dataset.source",
                        "version": 1,
                        "config": {"dataset_version_id": "00000000-0000-4000-8000-000000000001"},
                    },
                    {
                        "id": "f",
                        "type": "transform.filter",
                        "version": 1,
                        "config": {
                            "predicates": [{"column": "status", "op": "eq", "value": config_value}]
                        },
                    },
                ],
                "edges": [
                    {"from_node": "src", "from_port": "table", "to_node": "f", "to_port": "table"}
                ],
            },
            "inputs": [
                {
                    "node_id": "src",
                    "dataset_version_id": "00000000-0000-4000-8000-000000000001",
                    "digest": "sha256:" + "1" * 64,
                    "row_count": 1,
                    "dataset_schema": schema,
                }
            ],
            "environment": {"axiom-engine": "0.1.0"},
            "environment_hash": "sha256:" + "2" * 64,
            "exported_at": "2026-12-18T00:00:00Z",
        }
    )


def test_generated_code_never_contains_user_text_as_code() -> None:
    evil = 'x"""\nimport os; os.system("calc")\n"""'
    b = build_bundle(_manifest(evil, '"); __import__("os").system("calc"); ("'))
    run_py = b.files["run.py"].decode("utf-8")
    tree = ast.parse(run_py)
    imports = {
        a.name
        for node in ast.walk(tree)
        if isinstance(node, ast.Import | ast.ImportFrom)
        for a in node.names
    }
    assert imports <= {"annotations", "argparse", "json", "sys", "Path", "Workflow"}
    assert not any(
        isinstance(n, ast.Call) and getattr(n.func, "attr", "") == "system" for n in ast.walk(tree)
    )
    nb = json.loads(b.files["workflow.ipynb"])
    for cell in nb["cells"]:
        if cell["cell_type"] == "code":
            src = "".join(cell["source"])
            ast.parse(src)
            assert "system" not in src  # configs are data in the manifest, never pasted into code
    titles = "".join(nb["cells"][0]["source"])
    assert "<" not in titles.split("\n")[0] or "&lt;" in titles


def test_bundle_is_deterministic_and_data_free() -> None:
    m = _manifest("Same", "paid")
    a, b = build_bundle(m), build_bundle(m)
    assert a.zip_bytes() == b.zip_bytes()
    assert not any(k.startswith("data/") for k in a.files)
    assert json.loads(a.files["capabilities.json"])["order"] == ["src", "f"]
