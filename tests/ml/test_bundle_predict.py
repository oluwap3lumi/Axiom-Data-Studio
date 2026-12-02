"""Trusted model bundles (sign → verify → load) and inference with schema validation."""

from __future__ import annotations

import datetime as dt
from pathlib import Path

import duckdb
import numpy as np
import pytest

from axiom_engine.errors import EngineError
from axiom_engine.execution.context import ExecutionContext
from axiom_engine.ml import bundle as bundle_mod
from axiom_engine.ml.bundle import ModelSigner
from axiom_engine.ml.forecast import forecast_from_bundle
from axiom_engine.ml.predict import predict_dataset, write_predictions
from tests.ml.helpers import D, F, I, S, classification_data, monthly, regression_data, train
from tests.stats.helpers import write_table

REG = {
    "task": "regression",
    "target": "y",
    "features": [{"column": c} for c in ("x1", "x2", "cat")],
    "models": ["baseline", "linear", "random_forest"],
}


def _ctx(tmp: Path) -> ExecutionContext:
    return ExecutionContext(tmp / "pctx")


def test_reloaded_model_reproduces_test_predictions_exactly(tmp_path: Path) -> None:
    path, schema = regression_data(tmp_path)
    for model in ("linear", "random_forest", "gradient_boosting"):
        _, out = train(tmp_path, path, schema, {**REG, "models": ["baseline", model]})
        signer = ModelSigner.for_workspace(tmp_path / "ws")
        tag = signer.dump(out.bundle, tmp_path / "model.pkl")
        loaded = ModelSigner.for_workspace(tmp_path / "ws").load(tmp_path / "model.pkl", tag)
        frame, report = predict_dataset(loaded, path, schema, _ctx(tmp_path))
        stored = out.predictions.set_index("row_number")["prediction"]
        again = frame.set_index("row_number").loc[stored.index, "prediction"]
        assert np.array_equal(again.to_numpy(), stored.to_numpy()), model  # bitwise, same env
        assert report.n_scored == 600 and not any(report.unknown_categories.values())


def test_classifier_reload_reproduces_probabilities(tmp_path: Path) -> None:
    path, schema = classification_data(tmp_path)
    cfg = {
        "task": "classification",
        "target": "label",
        "features": [{"column": c} for c in ("x1", "x2", "seg")],
        "models": ["baseline", "logistic"],
    }
    _, out = train(tmp_path, path, schema, cfg)
    signer = ModelSigner.for_workspace(tmp_path / "ws")
    tag = signer.dump(out.bundle, tmp_path / "m.pkl")
    frame, _ = predict_dataset(signer.load(tmp_path / "m.pkl", tag), path, schema, _ctx(tmp_path))
    stored = out.predictions.set_index("row_number")
    again = frame.set_index("row_number").loc[stored.index]
    assert np.array_equal(again["p_yes"].to_numpy(), stored["p_yes"].to_numpy())
    assert (again["prediction"] == stored["prediction"]).all()


def test_tampered_foreign_or_mismatched_bundles_are_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    signer = ModelSigner.for_workspace(tmp_path / "ws")
    tag = signer.dump({"task": "regression", "pipeline": None}, tmp_path / "m.pkl")
    data = bytearray((tmp_path / "m.pkl").read_bytes())
    data[-5] ^= 0xFF
    (tmp_path / "bad.pkl").write_bytes(bytes(data))
    with pytest.raises(EngineError) as exc:
        signer.load(tmp_path / "bad.pkl", tag)
    assert exc.value.code == "model_signature_invalid"
    with pytest.raises(EngineError) as exc:  # another workspace's key
        ModelSigner.for_workspace(tmp_path / "other").load(tmp_path / "m.pkl", tag)
    assert exc.value.code == "model_signature_invalid"
    # Same key file is reused (not regenerated) across instances.
    assert ModelSigner.for_workspace(tmp_path / "ws").tag(b"x") == signer.tag(b"x")
    monkeypatch.setattr(bundle_mod, "_bundle_environment", lambda: {"scikit-learn": "0.0"})
    with pytest.raises(EngineError) as exc:
        signer.load(tmp_path / "m.pkl", tag)
    assert exc.value.code == "model_environment_mismatch"


def test_inference_validates_schema_and_reports_unknowns(tmp_path: Path) -> None:
    path, schema = regression_data(tmp_path)
    _, out = train(tmp_path, path, schema, {**REG, "models": ["baseline", "linear"]})
    b = out.bundle
    new, new_schema = write_table(
        tmp_path / "new.parquet",
        {
            "row_id": (I, [1, 2, 3, 4]),
            "x1": (F, [0.0, None, 1.0, 2.0]),
            "x2": (F, [5.0, 5.0, None, 4.0]),
            "cat": (S, ["a", "zzz", None, "b"]),
        },
    )
    frame, rep = predict_dataset(b, new, new_schema, _ctx(tmp_path))
    assert rep.n_scored == 4 and np.all(np.isfinite(frame["prediction"]))
    assert rep.missing_values == {"x1": 1, "x2": 1, "cat": 1}
    assert rep.unknown_categories == {"cat": 1}
    assert any("not seen in training" in w for w in rep.warnings)
    # Pass-through columns keep their native types (joined in DuckDB).
    n = write_predictions(
        frame, tmp_path / "p.parquet", _ctx(tmp_path), source=new, keep_columns=["row_id"]
    )
    rows = duckdb.sql(
        "SELECT row_id, typeof(row_id), prediction "
        f"FROM read_parquet('{(tmp_path / 'p.parquet').as_posix()}') ORDER BY row_number"
    ).fetchall()
    assert n == 4 and [r[0] for r in rows] == [1, 2, 3, 4] and rows[0][1] == "BIGINT"
    # Missing feature / changed type are refused, never filled in.
    miss, miss_schema = write_table(
        tmp_path / "miss.parquet", {"x1": (F, [1.0]), "cat": (S, ["a"])}
    )
    with pytest.raises(EngineError) as exc:
        predict_dataset(b, miss, miss_schema, _ctx(tmp_path))
    assert exc.value.code == "missing_features" and exc.value.details["missing"] == ["x2"]
    bad, bad_schema = write_table(
        tmp_path / "bad.parquet", {"x1": (S, ["1"]), "x2": (F, [1.0]), "cat": (S, ["a"])}
    )
    with pytest.raises(EngineError) as exc:
        predict_dataset(b, bad, bad_schema, _ctx(tmp_path))
    assert exc.value.code == "feature_type_mismatch"
    dates, d_schema = write_table(
        tmp_path / "d.parquet",
        {"x1": (F, [1.0]), "x2": (F, [1.0]), "cat": (D, [dt.date(2024, 1, 1)])},
    )
    with pytest.raises(EngineError) as exc:
        predict_dataset(b, dates, d_schema, _ctx(tmp_path))
    assert exc.value.code == "feature_type_mismatch"


def test_forecast_bundle_reload_reproduces_forecast(tmp_path: Path) -> None:
    rng = np.random.default_rng(0)
    y = 50 + np.tile([3, 1, -1, -3.0], 15) + rng.normal(0, 0.3, 60)
    path, schema = write_table(
        tmp_path / "q.parquet", {"q": (D, monthly(dt.date(2010, 1, 1), 60)), "v": (F, y.tolist())}
    )
    checked = []
    for model in ("ets", "arima", "seasonal_naive"):
        cfg = {
            "task": "forecast",
            "time_column": "q",
            "value_column": "v",
            "season_length": 4,
            "horizon": 6,
            "models": [model],
            "arima": {"order": [1, 0, 0], "seasonal_order": [1, 0, 0]},
        }
        _, out = train(tmp_path, path, schema, cfg)
        if out.result.selected_model != model:  # a baseline won; its bundle is checked below
            continue
        signer = ModelSigner.for_workspace(tmp_path / "ws")
        tag = signer.dump(out.bundle, tmp_path / "f.pkl")
        mean, _, _ = forecast_from_bundle(signer.load(tmp_path / "f.pkl", tag))
        assert np.array_equal(mean, np.asarray(out.bundle["forecast_mean"])), model
        checked.append(model)
    assert len(checked) >= 2, checked
