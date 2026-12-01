"""API integration: auth, hosts, projects, persistence, full CSV -> snapshot -> profile slice."""

from __future__ import annotations

import hashlib
from pathlib import Path
from typing import Any

import duckdb
from fastapi.testclient import TestClient

from axiom_api.main import create_app
from axiom_api.persistence.migrate import head_revision
from axiom_api.settings import Settings
from axiom_api.state import AppState
from axiom_runner.worker import Runner
from tests.conftest import FIXTURES, TOKEN, drain

V1 = "/api/v1"
MISSING = "00000000-0000-4000-8000-000000000000"


def _project(client: TestClient, name: str = "Commercial demo") -> dict[str, Any]:
    r = client.post(f"{V1}/projects", json={"name": name, "description": "synthetic"})
    assert r.status_code == 201, r.text
    return dict(r.json())


def _upload(
    client: TestClient, pid: str, name: str = "orders_golden.csv", content: bytes | None = None
) -> Any:
    data = content if content is not None else (FIXTURES / name).read_bytes()
    return client.post(
        f"{V1}/projects/{pid}/uploads",
        content=data,
        headers={"Content-Type": "application/octet-stream", "X-Axiom-Filename": name},
    )


def _import_body(upload: dict[str, Any], dataset_name: str = "orders") -> dict[str, Any]:
    ins = upload["inspection"]
    return {
        "upload_id": upload["id"],
        "dataset_name": dataset_name,
        "options": {
            "dialect": ins["dialect"],
            "columns": [
                {
                    "source_index": c["index"],
                    "name": c["suggested_name"],
                    "logical_type": c["suggested_type"],
                    "precision": c["precision"],
                    "scale": c["scale"],
                }
                for c in ins["columns"]
            ],
        },
    }


# --- P0: health, auth, hosts, projects ---------------------------------------------------
def test_health_is_public_and_safe(anon_client: TestClient) -> None:
    r = anon_client.get(f"{V1}/health")
    assert r.status_code == 200
    body = r.json()
    assert body["status"] == "ok" and body["schema_revision"] == head_revision()
    assert TOKEN not in r.text and "axiom_home" not in r.text
    assert r.headers["X-Request-ID"]


def test_unauthenticated_and_wrong_token_rejected(anon_client: TestClient) -> None:
    r = anon_client.get(f"{V1}/projects")
    assert r.status_code == 401 and r.json()["code"] == "unauthorized"
    assert r.json()["request_id"]
    r = anon_client.get(f"{V1}/projects", headers={"Authorization": "Bearer nope"})
    assert r.status_code == 401
    r = anon_client.post(f"{V1}/projects", json={"name": "x"})
    assert r.status_code == 401


def test_untrusted_host_rejected(client: TestClient) -> None:
    r = client.get(f"{V1}/health", headers={"Host": "evil.example"})
    assert r.status_code == 400


def test_project_crud_and_validation(client: TestClient) -> None:
    p = _project(client, "  Revenue   Review ")
    assert p["name"] == "Revenue Review"
    assert client.get(f"{V1}/projects/{p['id']}").json()["id"] == p["id"]
    listing = client.get(f"{V1}/projects").json()
    assert listing["total"] == 1 and listing["items"][0]["id"] == p["id"]
    dup = client.post(f"{V1}/projects", json={"name": "revenue review"})
    assert dup.status_code == 409 and dup.json()["code"] == "project_name_conflict"
    assert client.get(f"{V1}/projects/not-a-uuid").status_code == 422
    nf = client.get(f"{V1}/projects/{MISSING}")
    assert nf.status_code == 404 and nf.json()["code"] == "project_not_found"
    for bad in ({"name": ""}, {"name": "   "}, {"name": "x" * 121}, {"name": "a", "extra": 1}):
        r = client.post(f"{V1}/projects", json=bad)
        assert r.status_code == 422 and r.json()["code"] == "validation_error"
    assert client.get(f"{V1}/projects?limit=0").status_code == 422
    assert client.get(f"{V1}/projects?limit=201").status_code == 422


def test_projects_persist_across_restart(settings: Settings, state: AppState) -> None:
    with TestClient(create_app(settings, state), headers={"Authorization": f"Bearer {TOKEN}"}) as c:
        pid = _project(c, "Persistent")["id"]
    state.engine.dispose()
    fresh = AppState.build(settings)  # new engine, re-runs migrations idempotently
    with TestClient(create_app(settings, fresh), headers={"Authorization": f"Bearer {TOKEN}"}) as c:
        assert c.get(f"{V1}/projects/{pid}").json()["name"] == "Persistent"


def test_errors_never_leak_internals(client: TestClient) -> None:
    r = client.get(f"{V1}/jobs/{MISSING}")
    assert r.status_code == 404
    assert set(r.json()) == {"code", "message", "request_id", "details"}


# --- P1 slice: upload -> inspect -> import -> snapshot -> profile -> preview/download -------
def test_full_csv_slice(client: TestClient, runner: Runner, tmp_path: Path) -> None:
    pid = _project(client)["id"]
    raw = (FIXTURES / "orders_golden.csv").read_bytes()
    up = _upload(client, pid)
    assert up.status_code == 201, up.text
    upload = up.json()
    assert upload["digest"] == "sha256:" + hashlib.sha256(raw).hexdigest()
    assert [c["suggested_type"] for c in upload["inspection"]["columns"]] == [
        "integer",
        "string",
        "string",
        "date",
        "float",
        "integer",
        "boolean",
    ]

    job = client.post(f"{V1}/projects/{pid}/datasets/import", json=_import_body(upload))
    assert job.status_code == 202, job.text
    job_id = job.json()["id"]
    assert job.json()["state"] == "queued"
    assert client.get(f"{V1}/jobs/{job_id}").headers.get("Retry-After") == "1"

    assert drain(runner) == 2  # import, then the chained profile job
    done = client.get(f"{V1}/jobs/{job_id}").json()
    assert done["state"] == "succeeded", done
    version_id = done["result"]["dataset_version_id"]
    profile_job = client.get(f"{V1}/jobs/{done['result']['profile_job_id']}").json()
    assert profile_job["state"] == "succeeded", profile_job

    datasets = client.get(f"{V1}/projects/{pid}/datasets").json()
    assert datasets["total"] == 1
    ds = datasets["items"][0]
    assert ds["name"] == "orders" and ds["version_count"] == 1
    v = ds["latest_version"]
    assert v["id"] == version_id and v["row_count"] == 8 and v["version_number"] == 1
    assert v["rejected_line_count"] == 0 and v["source_display_name"] == "orders_golden.csv"
    assert v["raw_artifact"]["digest"] == upload["digest"]

    # raw bytes preserved exactly
    raw_dl = client.get(f"{V1}/artifacts/{v['raw_artifact']['id']}/download")
    assert raw_dl.status_code == 200 and raw_dl.content == raw
    # normalized parquet downloadable and content-equivalent
    pq = client.get(f"{V1}/artifacts/{v['normalized_artifact']['id']}/download")
    assert pq.headers["X-Content-Digest"] == v["digest"]
    assert "attachment" in pq.headers["content-disposition"]
    pq_file = tmp_path / "dl.parquet"
    pq_file.write_bytes(pq.content)
    count, total = duckdb.connect().execute(
        f"SELECT count(*), sum(amount) FROM read_parquet('{pq_file.as_posix()}')"
    ).fetchone() or (None, None)
    assert count == 8 and total == 791.75

    # preview: paginated, ordered, JSON-safe
    prev = client.get(f"{V1}/dataset-versions/{version_id}/preview?limit=3&offset=6").json()
    assert prev["total_rows"] == 8 and len(prev["rows"]) == 2
    assert prev["rows"][1][2] == "Nörd" and prev["rows"][1][5] is None
    assert prev["rows"][0][3] == "2024-01-07"
    assert client.get(f"{V1}/dataset-versions/{version_id}/preview?limit=1001").status_code == 422

    prof = client.get(f"{V1}/dataset-versions/{version_id}/profile").json()
    env = prof["envelope"]
    assert env["method"]["id"] == "profile.basic" and env["population"]["exact"] is True
    assert env["inputs"][0]["artifact_digest"] == v["digest"]
    assert env["result"]["duplicate_row_count"] == 1
    amount = next(c for c in env["result"]["columns"] if c["name"] == "amount")
    assert amount["null_count"] == 1
    assert abs(amount["numeric"]["mean"] - 791.75 / 7) < 1e-9
    assert env["provenance"]["run_id"] == profile_job["run_id"]

    run = client.get(f"{V1}/runs/{done['run_id']}").json()
    assert run["status"] == "succeeded" and run["environment_hash"].startswith("sha256:")


def test_rerun_profile_and_new_version(client: TestClient, runner: Runner) -> None:
    pid = _project(client)["id"]
    upload = _upload(client, pid).json()
    client.post(f"{V1}/projects/{pid}/datasets/import", json=_import_body(upload))
    drain(runner)
    ds = client.get(f"{V1}/projects/{pid}/datasets").json()["items"][0]
    v1 = ds["latest_version"]["id"]
    r = client.post(f"{V1}/dataset-versions/{v1}/profile-runs", json={"top_k": 3})
    assert r.status_code == 202
    drain(runner)
    prof = client.get(f"{V1}/dataset-versions/{v1}/profile").json()
    assert prof["envelope"]["parameters"]["top_k"] == 3
    assert (
        client.post(
            f"{V1}/dataset-versions/{v1}/profile-runs", json={"mode": "sample", "sample_size": 10}
        ).status_code
        == 422
    )

    body = _import_body(upload)
    body.pop("dataset_name")
    body["dataset_id"] = ds["id"]
    client.post(f"{V1}/projects/{pid}/datasets/import", json=body)
    drain(runner)
    versions = client.get(f"{V1}/datasets/{ds['id']}/versions").json()
    assert [x["version_number"] for x in versions] == [2, 1]
    assert versions[0]["parent_version_id"] == v1
    dup = client.post(f"{V1}/projects/{pid}/datasets/import", json=_import_body(upload))
    assert dup.status_code == 409


def test_malformed_import_exposes_rejects(client: TestClient, runner: Runner) -> None:
    pid = _project(client)["id"]
    upload = _upload(client, pid, "orders_malformed.csv").json()
    body = _import_body(upload, "malformed")
    types = ["integer", "string", "date", "float"]
    for col, t in zip(body["options"]["columns"], types, strict=True):
        col["logical_type"] = t
    client.post(f"{V1}/projects/{pid}/datasets/import", json=body)
    drain(runner)
    v = client.get(f"{V1}/projects/{pid}/datasets").json()["items"][0]["latest_version"]
    assert v["row_count"] == 2 and v["rejected_line_count"] == 3
    assert any(w["code"] == "rows_rejected" for w in v["warnings"])
    rej = client.get(f"{V1}/dataset-versions/{v['id']}/rejects").json()
    assert sorted({r["line"] for r in rej["rows"]}) == [3, 4, 5]

    body2 = _import_body(upload, "strict")
    for col, t in zip(body2["options"]["columns"], types, strict=True):
        col["logical_type"] = t
    body2["options"]["on_row_error"] = "fail"
    jid = client.post(f"{V1}/projects/{pid}/datasets/import", json=body2).json()["id"]
    drain(runner)
    failed = client.get(f"{V1}/jobs/{jid}").json()
    assert failed["state"] == "failed" and failed["error_code"] == "rows_rejected"
    assert client.get(f"{V1}/projects/{pid}/datasets").json()["total"] == 1  # nothing partial
    retry = client.post(f"{V1}/jobs/{jid}/retry")
    assert retry.status_code == 202 and retry.json()["retry_of"] == jid


def test_upload_limits_and_formats(client: TestClient) -> None:
    pid = _project(client)["id"]
    big = _upload(client, pid, "big.csv", b"a,b\n" + b"1,2\n" * 300_000)  # > 1 MiB test limit
    assert big.status_code == 413 and big.json()["code"] == "upload_too_large"
    assert _upload(client, pid, "tool.exe", b"MZ").status_code == 415
    bad_xlsx = _upload(client, pid, "data.xlsx", b"PK\x03\x04garbage")
    assert bad_xlsx.status_code == 422 and bad_xlsx.json()["code"] == "xlsx_invalid"
    assert _upload(client, pid, "fake.csv", b"PK\x03\x04zip").json()["code"] == "format_mismatch"
    legacy = _upload(client, pid, "old.xlsx", b"\xd0\xcf\x11\xe0" + b"\x00" * 64)
    assert legacy.json()["code"] == "unsupported_format"
    assert _upload(client, pid, "empty.csv", b"").status_code == 422
    assert _upload(client, MISSING).status_code == 404


def test_cross_project_upload_rejected(client: TestClient) -> None:
    a = _project(client, "A")["id"]
    b = _project(client, "B")["id"]
    upload = _upload(client, a).json()
    r = client.post(f"{V1}/projects/{b}/datasets/import", json=_import_body(upload))
    assert r.status_code == 404 and r.json()["code"] == "upload_not_found"


def test_cancel_queued_job_via_api(client: TestClient) -> None:
    pid = _project(client)["id"]
    upload = _upload(client, pid).json()
    jid = client.post(f"{V1}/projects/{pid}/datasets/import", json=_import_body(upload)).json()[
        "id"
    ]
    r = client.post(f"{V1}/jobs/{jid}/cancel")
    assert r.status_code == 200 and r.json()["state"] == "cancelled"
    assert client.post(f"{V1}/jobs/{jid}/cancel").status_code == 409


def test_reinspect_with_explicit_dialect(client: TestClient) -> None:
    pid = _project(client)["id"]
    up = _upload(client, pid, "orders_semicolon_latin1.csv").json()
    r = client.post(
        f"{V1}/uploads/{up['id']}/inspect",
        json={"dialect": {"encoding": "latin-1", "delimiter": ";"}},
    )
    assert r.status_code == 200
    assert r.json()["sample_rows"][0][1] == "São Paulo"
