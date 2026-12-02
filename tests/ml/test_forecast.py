"""Forecasting: baselines, interval formulas, rolling-origin backtests that use only past
data, statsmodels cross-checks and series validation (frequency, gaps, duplicates)."""

from __future__ import annotations

import datetime as dt
from pathlib import Path

import numpy as np
import pytest
from scipy.stats import norm

from axiom_engine.errors import EngineError
from tests.ml.helpers import D, F, candidate, monthly, selected, table, train
from tests.stats.helpers import write_table

SEASON = np.array([5, 3, 0, -2, -4, -5, -3, 0, 2, 4, 6, 4.0])


def _seasonal(
    tmp: Path, n: int = 96, seed: int = 0, name: str = "s.parquet"
) -> tuple[Path, object, np.ndarray]:
    rng = np.random.default_rng(seed)
    y = 100 + np.tile(SEASON, n // 12 + 1)[:n] + rng.normal(0, 1, n)
    path, schema = write_table(
        tmp / name, {"month": (D, monthly(dt.date(2015, 1, 1), n)), "sales": (F, y.tolist())}
    )
    return path, schema, y


CFG = {"task": "forecast", "time_column": "month", "value_column": "sales", "horizon": 12}


def test_seasonal_series_beats_naive_and_outputs_are_labelled(tmp_path: Path) -> None:
    path, schema, _y = _seasonal(tmp_path)
    env, out = train(tmp_path, path, schema, CFG)
    r = env.result
    assert r.model_card.training_data["frequency"] == "month"
    assert {c.model_id for c in r.candidates} == {"naive", "seasonal_naive", "ets"}
    naive = candidate(env, "naive").test[0].value
    assert candidate(env, "seasonal_naive").test[0].value < naive / 2
    assert selected(env).model_id in {"seasonal_naive", "ets"}
    kinds = out.predictions.groupby("kind").size().to_dict()
    assert kinds["history"] == 96 and kinds["forecast"] == 12 and kinds["backtest"] == 3 * 5 * 12
    fc = table(env, "forecast")
    assert [row["period"] for row in fc][:2] == ["2023-01-01", "2023-02-01"]
    assert all(row["lower"] < row["mean"] < row["upper"] for row in fc)
    assert "not evidence of forecast accuracy" in " ".join(r.interpretation)


def test_naive_and_seasonal_naive_intervals_match_hand_formulas(tmp_path: Path) -> None:
    y = np.array([10, 12, 11, 15, 14, 13, 17, 16, 18, 21, 19, 22, 20, 23, 25, 24.0])
    path, schema = write_table(
        tmp_path / "n.parquet",
        {"month": (D, monthly(dt.date(2020, 1, 1), 16)), "sales": (F, y.tolist())},
    )
    env, out = train(
        tmp_path,
        path,
        schema,
        {
            **CFG,
            "horizon": 5,
            "season_length": 4,
            "models": ["naive", "seasonal_naive"],
            "backtest": {"origins": 1},
            "interval_level": 0.9,
        },
    )
    z = norm.ppf(0.95)
    f = out.predictions[(out.predictions.kind == "forecast")]
    sel = selected(env).model_id
    if sel == "naive":
        sigma = np.sqrt(np.mean(np.diff(y) ** 2))
        h = np.arange(1, 6)
        mean, sd = np.full(5, y[-1]), sigma * np.sqrt(h)
    else:
        e = y[4:] - y[:-4]
        sigma = np.sqrt(np.mean(e**2))
        h = np.arange(1, 6)
        mean = y[-4:][(h - 1) % 4]
        sd = sigma * np.sqrt((h - 1) // 4 + 1)
    np.testing.assert_allclose(f["value"], mean, rtol=1e-12)
    np.testing.assert_allclose(f["upper"] - f["value"], z * sd, rtol=1e-12)
    np.testing.assert_allclose(f["value"] - f["lower"], z * sd, rtol=1e-12)
    # Backtest metrics recomputed independently for the naive model at the single origin.
    o = 16 - 5
    err = y[o:] - y[o - 1]
    nv = candidate(env, "naive").test
    assert nv[0].value == pytest.approx(np.mean(np.abs(err)), rel=1e-12)
    assert nv[1].value == pytest.approx(np.sqrt(np.mean(err**2)), rel=1e-12)


def test_backtest_forecasts_use_only_data_before_each_origin(tmp_path: Path) -> None:
    """Changing values on or after the last origin must not change that origin's forecasts."""
    path, schema, y = _seasonal(tmp_path)
    cfg = {
        **CFG,
        "models": ["naive", "seasonal_naive", "ets", "arima"],
        "arima": {"order": [1, 0, 0], "seasonal_order": [1, 0, 0]},
    }
    _, out = train(tmp_path, path, schema, cfg)
    o_last = 96 - 12
    y2 = y.copy()
    y2[o_last:] += 1000.0
    p2, s2 = write_table(
        tmp_path / "s2.parquet",
        {"month": (D, monthly(dt.date(2015, 1, 1), 96)), "sales": (F, y2.tolist())},
    )
    _, out2 = train(tmp_path, p2, s2, cfg)
    origin = monthly(dt.date(2015, 1, 1), 96)[o_last].isoformat()
    for frame in (out.predictions, out2.predictions):
        assert set(frame[frame.kind == "backtest"]["origin"]) >= {origin}
    a = out.predictions.query("kind == 'backtest' and origin == @origin").sort_values(
        ["model", "step"]
    )
    b = out2.predictions.query("kind == 'backtest' and origin == @origin").sort_values(
        ["model", "step"]
    )
    assert set(a["model"]) == {"naive", "seasonal_naive", "ets", "arima"}
    np.testing.assert_array_equal(
        a[["value", "lower", "upper"]].to_numpy(), b[["value", "lower", "upper"]].to_numpy()
    )


def test_ets_and_arima_match_direct_statsmodels_fits(tmp_path: Path) -> None:
    import pandas as pd
    from statsmodels.tsa.arima.model import ARIMA
    from statsmodels.tsa.exponential_smoothing.ets import ETSModel

    path, schema, y = _seasonal(tmp_path)
    env, out = train(
        tmp_path,
        path,
        schema,
        {**CFG, "models": ["ets"], "ets": {"trend": "add", "damped": True, "seasonal": "add"}},
    )
    o = 96 - 12
    ref = ETSModel(
        pd.Series(y[:o]),
        error="add",
        trend="add",
        damped_trend=True,
        seasonal="add",
        seasonal_periods=12,
    ).fit(disp=False)
    frame = ref.get_prediction(start=o, end=o + 11).summary_frame(alpha=0.05)
    origin = monthly(dt.date(2015, 1, 1), 96)[o].isoformat()  # noqa: F841 - used by query()
    f = out.predictions.query(
        "kind == 'backtest' and model == 'ets' and origin == @origin"
    ).sort_values("step")
    np.testing.assert_allclose(f["value"], frame["mean"], rtol=1e-10)
    np.testing.assert_allclose(f["upper"], frame["pi_upper"], rtol=1e-10)
    assert env.result.candidates[-1].params["damped"] is True
    env, out = train(
        tmp_path,
        path,
        schema,
        {**CFG, "models": ["arima"], "arima": {"order": [1, 0, 0], "seasonal_order": [1, 0, 0]}},
    )
    bt = out.predictions.query("kind == 'backtest' and model == 'arima'")
    o = 96 - 12
    ref = ARIMA(pd.Series(y[:o]), order=(1, 0, 0), seasonal_order=(1, 0, 0, 12)).fit()
    exp = ref.get_forecast(12).summary_frame(alpha=0.05)
    last = bt[bt.origin == monthly(dt.date(2015, 1, 1), 96)[o].isoformat()].sort_values("step")
    np.testing.assert_allclose(last["value"], exp["mean"], rtol=1e-10)
    np.testing.assert_allclose(last["lower"], exp["mean_ci_lower"], rtol=1e-10)


def test_frequency_inference_and_aggregation(tmp_path: Path) -> None:
    rng = np.random.default_rng(1)
    days = [dt.date(2024, 1, 1) + dt.timedelta(days=i) for i in range(70)]
    path, schema = write_table(
        tmp_path / "d.parquet",
        {
            "day": (D, days),
            "v": (
                F,
                (20 + np.tile([0, 1, 2, 3, 2, 1, -5.0], 10) + rng.normal(0, 0.1, 70)).tolist(),
            ),
        },
    )
    env, _ = train(
        tmp_path,
        path,
        schema,
        {"task": "forecast", "time_column": "day", "value_column": "v", "horizon": 7},
    )
    assert env.result.model_card.training_data["frequency"] == "day"
    assert candidate(env, "seasonal_naive").params == {"season_length": 7}
    # Transaction rows aggregated to weekly sums; empty weeks declared zero.
    ts = [dt.date(2024, 1, 1) + dt.timedelta(days=int(d)) for d in rng.integers(0, 7 * 40, 300)]
    ts = [t for t in ts if not (dt.date(2024, 3, 4) <= t < dt.date(2024, 3, 11))]  # one empty week
    p2, s2 = write_table(tmp_path / "t.parquet", {"t": (D, ts), "amount": (F, [1.0] * len(ts))})
    base = {
        "task": "forecast",
        "time_column": "t",
        "value_column": "amount",
        "frequency": "week",
        "aggregation": "sum",
        "horizon": 4,
        "season_length": 4,
    }
    with pytest.raises(EngineError) as exc:
        train(tmp_path, p2, s2, base)
    assert exc.value.code == "series_gaps" and exc.value.details["missing"] == 1
    env2, out2 = train(tmp_path, p2, s2, {**base, "empty_periods": "zero"})
    hist = out2.predictions[out2.predictions.kind == "history"]
    assert hist["value"].sum() == len(ts)
    assert (
        next(c for c in env2.result.checks if c.assumption_id == "regular_series").statistic == 1.0
    )


@pytest.mark.parametrize(
    ("rows", "cfg", "code"),
    [
        (
            [("2024-01-01", 1.0), ("2024-01-01", 2.0), ("2024-01-02", 3.0)],
            {},
            "duplicate_timestamps",
        ),
        (
            [("2024-01-01", 1.0), ("2024-01-04", 2.0), ("2024-01-09", 3.0), ("2024-01-20", 4.0)],
            {},
            "irregular_series",
        ),
        (
            [(f"2024-01-{d:02d}", float(d)) for d in range(1, 13)],
            {"horizon": 7},
            "series_too_short",
        ),
        (
            [(f"2024-01-{d:02d}", float(d)) for d in range(1, 13)],
            {"aggregation": "sum"},
            "invalid_config",
        ),
        (
            [(f"2024-01-{d:02d}", float(d)) for d in range(1, 13)],
            {"empty_periods": "zero"},
            "invalid_config",
        ),
    ],
)
def test_invalid_series_are_refused(tmp_path: Path, rows: list, cfg: dict, code: str) -> None:
    path, schema = write_table(
        tmp_path / "x.parquet",
        {"t": (D, [dt.date.fromisoformat(r[0]) for r in rows]), "v": (F, [r[1] for r in rows])},
    )
    with pytest.raises(EngineError) as exc:
        train(
            tmp_path,
            path,
            schema,
            {"task": "forecast", "time_column": "t", "value_column": "v", "horizon": 3, **cfg},
        )
    assert exc.value.code == code
