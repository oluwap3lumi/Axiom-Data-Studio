"""Model training under the execution contract (ADR-006): a long scikit-learn fit in a real
spawned job process is cancelled by force; nothing is registered and staging is cleaned."""

from __future__ import annotations

import threading
import time
from pathlib import Path

import numpy as np
import pytest
from fastapi.testclient import TestClient

from axiom_api.settings import Settings
from axiom_runner.worker import Runner
from tests.integration.test_api_workflows import _import, _project
from tests.integration.test_stats_resources import _state

pytestmark = pytest.mark.timeout(300)
V1 = "/api/v1"


def test_long_training_is_cancelled_and_nothing_is_registered(
    client: TestClient, settings: Settings, tmp_path: Path
) -> None:
    iso = _state(client, settings, cancel_grace_s=1.0, job_memory_mb=3072)
    runner = Runner(iso)
    rng = np.random.default_rng(1)
    n = 20_000
    x = rng.normal(0, 1, (n, 5))
    y = x @ np.array([1, -1, 0.5, 2, 0]) + rng.normal(0, 1, n)
    csv = tmp_path / "big.csv"
    lines = [
        "a,b,c,d,e,y",
        *(",".join(f"{v:.5f}" for v in (*row, t)) for row, t in zip(x, y, strict=True)),
    ]
    csv.write_text("\n".join(lines) + "\n", encoding="utf-8")
    pid = _project(client, "ML resources")
    ds = _import(client, runner, pid, csv, "big", types=dict.fromkeys("abcdey", "float"))
    cfg = {
        "task": "regression",
        "target": "y",
        "features": [{"column": c} for c in "abcde"],
        "models": ["baseline", "random_forest"],
        "tuning": "grid",
        "split": {"cv_folds": 10},
    }
    job = client.post(
        f"{V1}/dataset-versions/{ds['latest_version']['id']}/model-trainings", json={"config": cfg}
    ).json()
    staging_before = sum(1 for _ in (iso.store.root / "staging").iterdir())
    t = threading.Thread(target=runner.run_once)
    t.start()
    deadline = time.monotonic() + 60
    while client.get(f"{V1}/jobs/{job['id']}").json()["state"] != "running":
        assert time.monotonic() < deadline
        time.sleep(0.1)
    time.sleep(6)  # inside the grid search (minutes of work)
    assert client.post(f"{V1}/jobs/{job['id']}/cancel").status_code == 200
    t.join(90)
    done = client.get(f"{V1}/jobs/{job['id']}").json()
    assert done["state"] == "cancelled", done
    assert sum(1 for _ in (iso.store.root / "staging").iterdir()) == staging_before
    assert client.get(f"{V1}/projects/{pid}/models").json()["total"] == 0
