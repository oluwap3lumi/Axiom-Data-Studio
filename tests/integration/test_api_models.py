"""P4 through the API + runner: train → registry → exports → scoring → new dataset version,
and the refusals (invalid configs, missing features, forecast scoring, model downloads,
tampered bundles). Engine numerics are tested in tests/ml."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import numpy as np
from fastapi.testclient import TestClient

from axiom_api.persistence.models import Artifact, ModelVersion
from axiom_api.state import AppState
from axiom_runner.worker import Runner
from tests.conftest import drain
from tests.integration.test_api_workflows import _import, _project

V1 = "/api/v1"


def _csv(tmp: Path, name: str, rows: list[str]) -> Path:
    p = tmp / name
    p.write_text("\n".join(rows) + "\n", encoding="utf-8")
    return p


def _training_csv(tmp: Path, n: int = 300) -> Path:
    rng = np.random.default_rng(5)
    x = rng.normal(0, 1, n)
    seg = rng.choice(["north", "south"], n)
    y = 1 + 2 * x + np.where(seg == "south", 1.5, 0) + rng.normal(0, 0.3, n)
    return _csv(
        tmp,
        "train.csv",
        ["x,seg,y", *(f"{a:.6f},{s},{b:.6f}" for a, s, b in zip(x, seg, y, strict=True))],
    )


CFG: dict[str, Any] = {
    "task": "regression",
    "name": "Demand model",
    "purpose": "Synthetic test",
    "target": "y",
    "features": [{"column": "x"}, {"column": "seg"}],
    "models": ["baseline", "linear"],
}
TYPES = {"x": "float", "y": "float", "seg": "string"}


def _train(client: TestClient, runner: Runner, vid: str, cfg: dict[str, Any]) -> dict[str, Any]:
    job = client.post(f"{V1}/dataset-versions/{vid}/model-trainings", json={"config": cfg})
    assert job.status_code == 202, job.text
    drain(runner)
    done = client.get(f"{V1}/jobs/{job.json()['id']}").json()
    assert done["state"] == "succeeded", done
    return done


def test_train_register_export_and_score(
    client: TestClient, runner: Runner, tmp_path: Path
) -> None:
    pid = _project(client, "Models")
    ds = _import(client, runner, pid, _training_csv(tmp_path), "train", types=TYPES)
    vid = ds["latest_version"]["id"]
    types = client.get(f"{V1}/ml/model-types").json()
    assert {(t["task"], t["id"]) for t in types} >= {
        ("regression", "linear"),
        ("classification", "logistic"),
        ("clustering", "kmeans"),
    }
    assert "discriminator" in client.get(f"{V1}/ml/training-schema").json()

    _train(client, runner, vid, CFG)
    models = client.get(f"{V1}/projects/{pid}/models").json()
    assert models["total"] == 1
    m = models["items"][0]
    assert (m["task"], m["algorithm"], m["primary_metric"]) == ("regression", "linear", "rmse")
    assert m["metrics"]["evaluation"] == "held-out test rows"
    assert m["metrics"]["selected"]["rmse"] < m["metrics"]["baseline"]["rmse"]
    detail = client.get(f"{V1}/models/{m['id']}").json()
    assert detail["can_score"] and detail["envelope"]["result"]["split"]["n_test"] == 60
    assert detail["envelope"]["inputs"][0]["dataset_version_id"] == vid
    assert [f["column"] for f in detail["feature_schema"]] == ["x", "seg"]

    card = client.get(f"{V1}/models/{m['id']}/export", params={"format": "model_card"})
    assert card.status_code == 200 and "# Model card: Demand model" in card.text
    assert "Held-out test rows" in card.text
    html = client.get(f"{V1}/models/{m['id']}/export", params={"format": "html"})
    assert html.headers["content-security-policy"].startswith("default-src 'none'")
    assert "<script" not in html.text.lower()

    # Score new data with a pass-through id; unseen category reported.
    new = _csv(tmp_path, "new.csv", ["id,x,seg", "1,0.5,north", "2,-1.0,south", "3,0.0,east"])
    nds = _import(
        client, runner, pid, new, "new", types={"id": "integer", "x": "float", "seg": "string"}
    )
    job = client.post(
        f"{V1}/models/{m['id']}/predictions",
        json={"dataset_version_id": nds["latest_version"]["id"], "keep_columns": ["id"]},
    )
    assert job.status_code == 202, job.text
    drain(runner)
    done = client.get(f"{V1}/jobs/{job.json()['id']}").json()
    assert done["state"] == "succeeded", done
    preds = client.get(f"{V1}/models/{m['id']}/predictions").json()["items"]
    assert preds[0]["n_rows"] == 3 and preds[0]["report"]["unknown_categories"] == {"seg": 1}
    out_vid = preds[0]["output_dataset_version_id"]
    rows = client.get(f"{V1}/dataset-versions/{out_vid}/preview").json()
    assert rows["columns"] == ["row_number", "id", "prediction"]
    assert rows["logical_types"][:2] == ["integer", "integer"]  # pass-through keeps its type
    pred = {r[1]: r[2] for r in rows["rows"]}
    # Linear model y ≈ 1 + 2x (+1.5 south): check against the generating process.
    assert abs(pred[1] - 2.0) < 0.3 and abs(pred[2] - 0.5) < 0.3


def test_refusals(client: TestClient, runner: Runner, state: AppState, tmp_path: Path) -> None:
    pid = _project(client, "Refusals")
    ds = _import(client, runner, pid, _training_csv(tmp_path), "train", types=TYPES)
    vid = ds["latest_version"]["id"]
    bad = client.post(
        f"{V1}/dataset-versions/{vid}/model-trainings", json={"config": {**CFG, "target": "nope"}}
    )
    assert bad.status_code == 422 and bad.json()["code"] == "unknown_column"
    bad = client.post(
        f"{V1}/dataset-versions/{vid}/model-trainings", json={"config": {**CFG, "task": "magic"}}
    )
    assert bad.status_code == 422 and bad.json()["code"] == "invalid_config"
    _train(client, runner, vid, CFG)
    mid = client.get(f"{V1}/projects/{pid}/models").json()["items"][0]["id"]

    miss = _import(
        client,
        runner,
        pid,
        _csv(tmp_path, "m.csv", ["x", "1.0", "2.0"]),
        "missing",
        types={"x": "float"},
    )
    r = client.post(
        f"{V1}/models/{mid}/predictions", json={"dataset_version_id": miss["latest_version"]["id"]}
    )
    assert r.status_code == 422 and r.json()["code"] == "missing_features"

    with state.sessions() as s:
        mv = s.get(ModelVersion, mid)
        assert mv is not None
        model_art = s.get(Artifact, mv.model_artifact_id)
        assert model_art is not None and model_art.kind == "model"
        art_id = model_art.id
        # Tamper with the stored tag: scoring must refuse before unpickling.
        mv.model_tag = "0" * 64
        s.commit()
    d = client.get(f"{V1}/artifacts/{art_id}/download")
    assert d.status_code == 403 and d.json()["code"] == "model_download_disabled"
    job = client.post(f"{V1}/models/{mid}/predictions", json={"dataset_version_id": vid}).json()
    drain(runner)
    done = client.get(f"{V1}/jobs/{job['id']}").json()
    assert done["state"] == "failed" and done["error_code"] == "model_signature_invalid"


def test_forecast_model_via_api(client: TestClient, runner: Runner, tmp_path: Path) -> None:
    rng = np.random.default_rng(2)
    season = [4, 2, -1, -3, -2, 0, 1, 3, 5, 2, -2, -4]
    rows = ["month,units"]
    for i in range(60):
        y, mo = 2019 + i // 12, i % 12 + 1
        rows.append(f"{y}-{mo:02d}-01,{100 + season[i % 12] + rng.normal(0, 0.5):.3f}")
    pid = _project(client, "Forecast")
    ds = _import(
        client,
        runner,
        pid,
        _csv(tmp_path, "f.csv", rows),
        "sales",
        types={"month": "date", "units": "float"},
    )
    vid = ds["latest_version"]["id"]
    _train(
        client,
        runner,
        vid,
        {
            "task": "forecast",
            "time_column": "month",
            "value_column": "units",
            "horizon": 6,
            "backtest": {"origins": 3},
        },
    )
    m = client.get(f"{V1}/projects/{pid}/models").json()["items"][0]
    assert m["task"] == "forecast" and m["metrics"]["evaluation"] == "rolling-origin backtest"
    detail = client.get(f"{V1}/models/{m['id']}").json()
    assert not detail["can_score"]
    fc = detail["envelope"]["result"]["charts"]["forecast"]
    assert fc["periods"][0] == "2024-01-01" and len(fc["mean"]) == 6
    r = client.post(f"{V1}/models/{m['id']}/predictions", json={"dataset_version_id": vid})
    assert r.status_code == 409 and r.json()["code"] == "unsupported_task"


def test_api_and_cli_training_results_are_identical(
    client: TestClient, runner: Runner, state: AppState, tmp_path: Path
) -> None:
    import json

    from axiom_api.persistence.models import DatasetVersion
    from axiom_cli.main import main as cli_main

    pid = _project(client, "Parity")
    ds = _import(client, runner, pid, _training_csv(tmp_path), "train", types=TYPES)
    vid = ds["latest_version"]["id"]
    _train(client, runner, vid, CFG)
    mid = client.get(f"{V1}/projects/{pid}/models").json()["items"][0]["id"]
    api_env = client.get(f"{V1}/models/{mid}").json()["envelope"]
    with state.sessions() as s:
        v = s.get(DatasetVersion, vid)
        assert v is not None
        art = s.get(Artifact, v.normalized_artifact_id)
        assert art is not None
        snap, schema = state.store.resolve(art.locator), v.schema_json
    out = tmp_path / "cli.json"
    code = cli_main(
        [
            "train",
            str(snap),
            "--config",
            json.dumps(CFG),
            "--schema",
            json.dumps(schema),
            "--dataset-version-id",
            vid,
            "--out",
            str(out),
            "--predictions",
            str(tmp_path / "p.parquet"),
            "--workspace",
            str(tmp_path / "cliws"),
        ]
    )
    assert code == 0
    cli_env = json.loads(out.read_text(encoding="utf-8"))
    for env in (api_env, cli_env):
        env["result"].pop("duration_ms")
        for c in env["result"]["candidates"]:
            c.pop("fit_seconds")
        env["provenance"].pop("run_id")
    assert cli_env["result"] == api_env["result"]
    assert cli_env["inputs"] == api_env["inputs"] and cli_env["parameters"] == api_env["parameters"]
    assert (tmp_path / "p.parquet").is_file()
