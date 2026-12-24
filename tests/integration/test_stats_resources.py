"""Statistical jobs under the execution contract (ADR-006): hard cancellation of a long
CPU-bound computation and an enforced memory budget, with real spawned job processes."""

from __future__ import annotations

import threading
import time
from dataclasses import replace
from pathlib import Path
from typing import Any

import numpy as np
import pytest
from fastapi.testclient import TestClient

from axiom_api.settings import Settings
from axiom_api.state import AppState
from axiom_runner.isolation import LINUX, WINDOWS
from axiom_runner.worker import Runner
from tests.integration.test_api_workflows import _import, _project
from tests.runner_marker_handlers import MARKER_ENV

pytestmark = pytest.mark.timeout(300)
V1 = "/api/v1"


def _dataset(client: TestClient, runner: Runner, tmp_path: Path, n: int) -> str:
    y = np.random.default_rng(7).normal(10, 2, n)
    csv = tmp_path / "big.csv"
    csv.write_text("y\n" + "\n".join(f"{v:.6f}" for v in y) + "\n", encoding="utf-8")
    pid = _project(client, "Stats resources")
    ds = _import(client, runner, pid, csv, "big", types={"y": "float"})
    return str(ds["latest_version"]["id"])


def _state(client: TestClient, settings: Settings, **kw: Any) -> AppState:
    return AppState.build(replace(settings, job_isolation="process", job_heartbeat_seconds=1, **kw))


def test_long_bootstrap_is_cancelled_by_force(
    client: TestClient, settings: Settings, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """SciPy's resampling loop never checks for cancellation: the runner must terminate the
    job process after the grace period, record it and remove the staging directory."""
    marker = tmp_path / "bootstrap_started"
    monkeypatch.setenv(MARKER_ENV, str(marker))  # inherited by the spawned job process
    iso = _state(
        client,
        settings,
        cancel_grace_s=1.0,
        job_memory_mb=2048,
        runner_handlers="tests.runner_marker_handlers",
        # The marker file lies outside the job sandbox; this test is about cancellation.
        job_sandbox="off",
    )
    runner = Runner(iso)
    vid = _dataset(client, runner, tmp_path, 20_000)
    job = client.post(
        f"{V1}/dataset-versions/{vid}/analysis-runs",
        json={
            "method_id": "test.bootstrap_ci",
            "config": {
                "variable": {"column": "y"},
                "method": "percentile",
                "n_resamples": 100_000,
                "seed": 3,
            },
        },
    ).json()
    staging_before = sum(1 for _ in (iso.store.root / "staging").iterdir())
    t = threading.Thread(target=runner.run_once)
    t.start()
    deadline = time.monotonic() + 120
    while not marker.exists() and time.monotonic() < deadline:
        time.sleep(0.05)
    assert marker.exists(), "the bootstrap never started"
    time.sleep(1)  # inside the resampling loop, which runs for many seconds
    cancelled_at = time.monotonic()
    assert client.post(f"{V1}/jobs/{job['id']}/cancel").status_code == 200
    t.join(90)
    stopped_after = time.monotonic() - cancelled_at
    done = client.get(f"{V1}/jobs/{job['id']}").json()
    assert done["state"] == "cancelled", done
    usage = client.get(f"{V1}/runs/{done['run_id']}").json()["resource_usage"]
    assert usage["terminated"] == "cancel_forced"
    assert stopped_after < 1.0 + 10  # grace period + polling/termination overhead
    assert sum(1 for _ in (iso.store.root / "staging").iterdir()) == staging_before
    assert (
        client.get(f"/api/v1/projects/{done['project_id']}/analysis-results").json()["total"] == 0
    )


@pytest.mark.skipif(not (WINDOWS or LINUX), reason="memory limits are advisory on this OS")
def test_memory_budget_stops_a_large_statistical_job(
    client: TestClient, settings: Settings, tmp_path: Path
) -> None:
    """A BCa bootstrap measured at ~905 MB peak is stopped by a 700 MB budget and reported."""
    setup = _state(client, settings, job_memory_mb=2048)
    vid = _dataset(client, Runner(setup), tmp_path, 20_000)
    iso = _state(client, settings, job_memory_mb=700)
    job = client.post(
        f"{V1}/dataset-versions/{vid}/analysis-runs",
        json={
            "method_id": "test.bootstrap_ci",
            "config": {"variable": {"column": "y"}, "method": "BCa", "n_resamples": 9999},
        },
    ).json()
    Runner(iso).run_once()
    done = client.get(f"{V1}/jobs/{job['id']}").json()
    assert done["state"] == "failed", done
    assert done["error_code"] == "memory_limit_exceeded", (
        done["error_code"],
        done["error_message"],
    )
