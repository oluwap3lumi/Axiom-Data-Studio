"""P8.3: the OS sandbox and project scope of real job processes.

On Linux with Landlock the probe must be refused everything outside its runtime, staging
and blob cache. On Windows only creating processes is refused (files and network are not
restricted, and the test checks that this stays documented truthfully). CI sets
``AXIOM_TEST_REQUIRE_SANDBOX=1`` on Linux so a missing Landlock fails instead of skipping.
"""

from __future__ import annotations

import os
import socket
from dataclasses import replace
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import pytest
from fastapi.testclient import TestClient

from axiom_api import jobs as jobq
from axiom_api.persistence.db import session_scope
from axiom_api.persistence.models import Job, Run
from axiom_api.settings import Settings
from axiom_api.state import AppState
from axiom_runner import sandbox
from axiom_runner.isolation import LINUX, WINDOWS
from axiom_runner.worker import Runner
from tests.conftest import FIXTURES, drain
from tests.integration.test_project_scope import _project_with_data

pytestmark = pytest.mark.timeout(300)
REQUIRE = os.environ.get("AXIOM_TEST_REQUIRE_SANDBOX") == "1"
CAPABILITY = sandbox.capability()


def _closed_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])  # nothing listens once the socket is closed


def _process_state(settings: Settings, **kw: Any) -> AppState:
    return AppState.build(
        replace(
            settings,
            job_isolation="process",
            runner_handlers="tests.runner_sandbox_handlers",
            job_memory_mb=2048,
            job_heartbeat_seconds=1,
            **kw,
        )
    )


def _probe(state: AppState, tmp_path: Path) -> tuple[dict[str, str], dict[str, Any]]:
    a = _project_with_data(state, tmp_path, "alpha")
    b = _project_with_data(state, tmp_path, "beta")
    outside = tmp_path / "outside.txt"  # next to the data home, not inside it
    outside.write_text("operator file", encoding="utf-8")
    secret = state.settings.home / "secrets" / "service_token"  # tests pass it in settings
    secret.parent.mkdir(parents=True, exist_ok=True)
    secret.write_text("not-a-real-token", encoding="utf-8")
    payload: dict[str, Any] = {
        "home": str(state.settings.home),
        "own_dataset": a["dataset"],
        "other_dataset": b["dataset"],
        "own_locator": a["locator"],
        "other_locator": b["locator"],
        "outside_file": str(outside),
        "secret_file": str(secret),
        "closed_port": _closed_port(),
    }
    if state.settings.database_url:
        payload["allowed_port"] = urlsplit(state.settings.database_url).port or 5432
    if LINUX:  # ADR-026 probes
        link = state.settings.home / "blobs" / "planted-link"
        link.parent.mkdir(parents=True, exist_ok=True)
        link.symlink_to(secret)
        other_home = tmp_path / "other-pool-home"
        other_home.mkdir()
        (other_home / "metadata.sqlite").write_bytes(b"other pool")
        payload |= {
            "planted_link": str(link),
            "other_home": str(other_home),
            "etc_file": "/etc/hostname",
        }
        for sock in ("/var/run/docker.sock", "/run/docker.sock"):
            if os.path.exists(sock):
                payload["docker_socket"] = sock
    with session_scope(state.sessions) as s:
        job_id = jobq.enqueue(s, project_id=a["project"], kind="test.probe", payload=payload).id
    assert Runner(state).run_once() == job_id
    with session_scope(state.sessions, write=False) as s:
        job = s.get(Job, job_id)
        assert job is not None
        run = s.get(Run, job.run_id)
        assert run is not None
        assert job.state == "succeeded", (job.error_code, job.error_message, job.error_details)
        return dict(job.result or {}), dict(run.resource_usage or {})


def test_job_process_is_sandboxed_and_scoped(settings: Settings, tmp_path: Path) -> None:
    if LINUX and REQUIRE and CAPABILITY != "full":
        pytest.fail("Landlock is required on this CI runner but unavailable")
    mode = "required" if CAPABILITY == "full" else "auto"
    state = _process_state(settings, job_sandbox=mode)
    result, usage = _probe(state, tmp_path)

    # Project scope: every platform.
    assert result["own_dataset"] == "allowed"
    assert result["own_blob"] == "allowed"
    assert result["other_dataset"] == "not_visible"
    assert result["other_blob"] == "project_scope_violation"
    assert result["write_staging"] == "allowed"
    assert usage["project_scope"].startswith("sessions and artifact store")
    report = usage["sandbox"]
    assert report["mode"] == mode

    if CAPABILITY == "full":
        assert report["mechanism"].startswith("landlock"), report
        for attempt in ("secret_file", "list_home", "outside_file", "write_home"):
            assert result[attempt] == "denied", (attempt, result)
        assert result["start_program"] == "denied", result
        abi = sandbox.landlock_abi()
        if abi >= 4:
            assert result["tcp_other_port"] == "denied", result
            if "tcp_allowed_port" in result:  # the PostgreSQL port stays reachable
                assert result["tcp_allowed_port"] == "allowed", result
        else:
            assert "not restricted" in report["network"]
        assert not (state.settings.home / "planted.txt").exists()
        _assert_adr026_escapes_refused(result, report, abi)
    elif WINDOWS:
        assert report["mechanism"] == "windows job object", report
        assert result["start_program"] not in ("allowed", "denied"), result  # quota refusal
        assert result["start_program"].startswith("oserror"), result
        # Documented limitation: files are not restricted on Windows.
        assert result["secret_file"] == "allowed"
        assert report["filesystem"] == "not restricted (Windows)"
    else:
        assert report["mechanism"] == "none"


def _assert_adr026_escapes_refused(
    result: dict[str, str], report: dict[str, Any], abi: int
) -> None:
    """ADR-026: processes, other processes, kernel interfaces, sockets, links, traversal."""
    assert report["system_calls"]["mechanism"].startswith("seccomp-bpf"), report
    assert report["memory_access"] == "not dumpable; no core dumps"
    for attempt in (
        "fork",
        "parent_environ",
        "parent_memory",
        "ptrace_parent",
        "new_namespace",
        "mount",
        "symlink_create",
        "symlink_follow",
        "traversal_open",
        "other_pool_home",
    ):
        assert result[attempt] == "denied", (attempt, result)
    if Path("/etc/hostname").exists():
        assert result["etc_unlisted"] == "denied", result
    assert result["thread"] == "allowed", result  # threads still work (DuckDB, BLAS)
    assert result["unix_socket"] == "oserror:97" and result["netlink_socket"] == "oserror:97"
    assert result["traversal_store"] not in ("allowed", "denied"), result  # refused by Axiom
    assert result["dumpable"] == "0"
    if abi >= 4:
        assert result["metadata_endpoint"] == "denied", result
    else:
        assert result["metadata_endpoint"] != "allowed", result
    # Documented limitation: UDP is the host firewall's job, and the report says so.
    assert result["udp"] == "allowed"
    assert "host firewall" in report["udp"]
    if "docker_socket" in result:
        assert result["docker_socket"] != "allowed", result  # no Unix sockets at all


def test_sandbox_off_still_scopes_the_project(settings: Settings, tmp_path: Path) -> None:
    state = _process_state(settings, job_sandbox="off")
    result, usage = _probe(state, tmp_path)
    assert usage["sandbox"] == {"mode": "off"}
    assert result["other_dataset"] == "not_visible"
    assert result["other_blob"] == "project_scope_violation"
    assert result["start_program"] == "allowed"


@pytest.mark.skipif(CAPABILITY == "full", reason="this computer can sandbox jobs")
def test_required_sandbox_refuses_to_start_where_unavailable(settings: Settings) -> None:
    state = _process_state(settings, job_sandbox="required")
    with pytest.raises(RuntimeError, match="cannot sandbox jobs"):
        Runner(state)


def test_production_jobs_run_inside_the_sandbox(
    client: TestClient, settings: Settings, tmp_path: Path
) -> None:
    """Import, profile, quality, model training (reads the signing key), prediction and a
    workflow run, all in sandboxed job processes."""
    from tests.integration.test_api_models import CFG, TYPES, _training_csv
    from tests.integration.test_api_workflows import ORDER_TYPES, _document, _import, _project

    mode = "required" if CAPABILITY == "full" else "auto"
    runner = Runner(_process_state(settings, job_sandbox=mode))
    pid = _project(client, "Sandboxed")
    train = _import(client, runner, pid, _training_csv(tmp_path), "train", types=TYPES)
    vid = train["latest_version"]["id"]
    jobs = [
        client.post(f"/api/v1/dataset-versions/{vid}/model-trainings", json={"config": CFG}),
        client.post(
            f"/api/v1/dataset-versions/{vid}/quality-runs",
            json={"rules": [{"id": "y_ok", "kind": "not_null", "columns": ["y"]}]},
        ),
    ]
    drain(runner)
    for job in jobs:
        assert job.status_code == 202, job.text
        done = client.get(f"/api/v1/jobs/{job.json()['id']}").json()
        assert done["state"] == "succeeded", done
    model = client.get(f"/api/v1/projects/{pid}/models").json()["items"][0]
    pred = client.post(
        f"/api/v1/models/{model['id']}/predictions", json={"dataset_version_id": vid}
    )
    orders = _import(client, runner, pid, FIXTURES / "orders.csv", "orders", types=ORDER_TYPES)
    customers = _import(client, runner, pid, FIXTURES / "customers.csv", "customers")
    wf = client.post(f"/api/v1/projects/{pid}/workflows", json={"name": "Sandboxed"}).json()
    rev = client.post(
        f"/api/v1/workflows/{wf['id']}/revisions",
        json={"document": _document(orders, customers)},
    ).json()
    run = client.post(f"/api/v1/workflow-revisions/{rev['id']}/runs", json={})
    drain(runner)
    for job in (pred, run):
        assert job.status_code == 202, job.text
        done = client.get(f"/api/v1/jobs/{job.json()['id']}").json()
        assert done["state"] == "succeeded", done
        usage = client.get(f"/api/v1/runs/{done['run_id']}").json()["resource_usage"]
        assert usage["isolation"] == "process"
        if CAPABILITY == "full":
            assert usage["sandbox"]["mechanism"].startswith("landlock"), usage
