"""P5B gate: analytic first-order solution vs numerical simulation, unit and bound errors
rejected, calibration recovers known parameters with honest uncertainty, holdout and
sensitivity reported, structural vs empirical quantities distinguished."""

from __future__ import annotations

import datetime as dt
from pathlib import Path
from typing import Any

import numpy as np
import pytest

from axiom_engine.errors import EngineError
from axiom_engine.mechanistic.model import SimulateRequest, simulate
from axiom_engine.mechanistic.templates import convert
from tests.ml.helpers import D, F
from tests.stats.helpers import run, table, write_table

DECAY = {"k": {"value": 0.3, "unit": "1/day"}, "x_inf": {"value": 0.0, "unit": "%"}}


@pytest.mark.parametrize("method", ["LSODA", "RK45", "Radau", "BDF"])
def test_first_order_numerical_matches_analytic(method: str) -> None:
    res = simulate(
        SimulateRequest(
            template="first_order_decay",
            state_unit="%",
            parameters={
                "k": {"value": 0.3, "unit": "1/day"},
                "x_inf": {"value": 20.0, "unit": "%"},
            },
            initial=100.0,
            horizon=30,
            points=301,
            solver={"method": method, "rtol": 1e-10, "atol": 1e-12},
        )
    )
    exact = 20 + 80 * np.exp(-0.3 * np.asarray(res.times))
    np.testing.assert_allclose(res.values, exact, rtol=1e-7, atol=1e-7)
    assert res.max_abs_error_vs_analytic is not None and res.max_abs_error_vs_analytic < 1e-6


def test_unit_conversion_is_applied() -> None:
    # 0.3/day expressed per hour, simulated in hours, equals the day-based trajectory.
    per_h = 0.3 / 24
    a = simulate(
        SimulateRequest(
            template="first_order_decay",
            time_unit="day",
            state_unit="%",
            parameters=DECAY,
            initial=100,
            horizon=10,
            points=11,
        )
    )
    b = simulate(
        SimulateRequest(
            template="first_order_decay",
            time_unit="h",
            state_unit="%",
            parameters={"k": {"value": per_h, "unit": "1/h"}, "x_inf": {"value": 0, "unit": "%"}},
            initial=100,
            horizon=240,
            points=11,
        )
    )
    np.testing.assert_allclose(a.values, b.values, rtol=1e-5)
    assert convert(0.3, "1/day", "rate", time_unit="h", state_unit="%", name="k") == pytest.approx(
        0.3 / 24
    )
    assert convert(
        48, "units/day", "state_rate", time_unit="h", state_unit="units", name="p"
    ) == pytest.approx(2.0)


@pytest.mark.parametrize(
    ("params", "code"),
    [
        ({"k": {"value": 0.3, "unit": "kg"}, "x_inf": {"value": 0, "unit": "%"}}, "unit_error"),
        (
            {"k": {"value": 0.3, "unit": "1/fortnight"}, "x_inf": {"value": 0, "unit": "%"}},
            "unit_error",
        ),
        (
            {"k": {"value": 0.3, "unit": "1/day"}, "x_inf": {"value": 0, "unit": "units"}},
            "unit_error",
        ),
        (
            {"k": {"value": -0.3, "unit": "1/day"}, "x_inf": {"value": 0, "unit": "%"}},
            "parameter_out_of_bounds",
        ),
        (
            {
                "k": {"value": 0.3, "unit": "1/day", "fit": True, "lower": 0.5, "upper": 1.0},
                "x_inf": {"value": 0, "unit": "%"},
            },
            "parameter_out_of_bounds",
        ),
        ({"k": {"value": 0.3, "unit": "1/day"}}, "invalid_config"),
    ],
)
def test_unit_and_bound_errors_are_rejected(params: dict[str, Any], code: str) -> None:
    with pytest.raises(EngineError) as exc:
        simulate(
            SimulateRequest(
                template="first_order_decay",
                state_unit="%",
                parameters=params,
                initial=100,
                horizon=10,
            )
        )
    assert exc.value.code == code


def _decay_data(
    tmp: Path,
    *,
    n: int = 40,
    k: float = 0.15,
    x_inf: float = 10.0,
    noise: float = 0.5,
    seed: int = 0,
) -> tuple[Path, Any]:
    rng = np.random.default_rng(seed)
    t = np.arange(n, dtype=float)
    y = x_inf + (100 - x_inf) * np.exp(-k * t) + rng.normal(0, noise, n)
    days = [dt.date(2024, 1, 1) + dt.timedelta(days=int(i)) for i in t]
    return write_table(
        tmp / "d.parquet",
        {"day": (D, days), "condition": (F, y.tolist())},
        units={"condition": "%"},
    )


FIT = {
    "template": "first_order_decay",
    "time_column": "day",
    "state_column": "condition",
    "state_unit": "%",
    "parameters": {
        "k": {"value": 0.05, "unit": "1/day", "fit": True, "lower": 0.001, "upper": 2},
        "x_inf": {"value": 0, "unit": "%", "fit": True, "lower": -50, "upper": 90},
    },
    "holdout_fraction": 0.25,
}


def test_calibration_recovers_known_decay_with_uncertainty(tmp_path: Path) -> None:
    path, schema = _decay_data(tmp_path)
    env = run(tmp_path, "mech.fit", path, schema, FIT)
    est = {e.name.split(" ")[0]: e for e in env.result.estimates}
    assert est["k"].ci_low < 0.15 < est["k"].ci_high and abs(est["k"].value - 0.15) < 0.01
    assert est["x_inf"].ci_low < 10 < est["x_inf"].ci_high
    assert est["k"].unit == "1/day" and est["x_inf"].unit == "%"
    metrics = {r["metric"]: r["value"] for r in table(env, "fit_metrics")}
    assert metrics["training RMSE"] < 0.7 and metrics["holdout RMSE (model)"] < 1.0
    assert (
        metrics["holdout RMSE (model)"] < metrics["holdout RMSE (persistence: last training value)"]
    )
    roles = {r["parameter"]: r["role"] for r in table(env, "parameters")}
    assert roles == {
        "k": "empirical (fitted)",
        "x_inf": "empirical (fitted)",
        "initial": "empirical (fitted)",
    }
    solver = next(c for c in env.result.assumption_checks if c.assumption_id == "solver_accuracy")
    assert solver.finding == "no_evidence_against" and solver.statistic < 1e-3
    traj = table(env, "trajectory")
    assert sum(r["split"] == "holdout" for r in traj) == 10
    sens = {r["parameter"]: r for r in table(env, "sensitivity")}
    assert (
        sens["k"]["final state at +10 %"] < sens["k"]["final state at −10 %"]
    )  # faster decay ⇒ lower
    assert any("structural assumptions" in s for s in env.result.interpretation)


def test_fixed_parameters_are_structural_and_bound_hits_flagged(tmp_path: Path) -> None:
    path, schema = _decay_data(tmp_path)
    cfg = {
        **FIT,
        "parameters": {
            "k": {"value": 0.05, "unit": "1/day", "fit": True, "lower": 0.001, "upper": 0.1},
            "x_inf": {"value": 10, "unit": "%"},
        },
    }
    env = run(tmp_path, "mech.fit", path, schema, cfg)
    roles = {r["parameter"]: r["role"] for r in table(env, "parameters")}
    assert roles["x_inf"] == "structural (fixed by you)"
    assert (
        next(c for c in env.result.assumption_checks if c.assumption_id == "bounds").finding
        == "evidence_against"
    )


def test_wrong_structure_shows_in_residual_diagnostics(tmp_path: Path) -> None:
    # Data follow a straight line; pure decay to 0 (x_inf fixed) cannot follow it.
    t = np.arange(40, dtype=float)
    y = 100 - 2.0 * t
    days = [dt.date(2024, 1, 1) + dt.timedelta(days=int(i)) for i in t]
    path, schema = write_table(
        tmp_path / "l.parquet", {"day": (D, days), "condition": (F, y.tolist())}
    )
    cfg = {
        **FIT,
        "parameters": {
            "k": {"value": 0.05, "unit": "1/day", "fit": True},
            "x_inf": {"value": 0, "unit": "%"},
        },
    }
    env = run(tmp_path, "mech.fit", path, schema, cfg)
    errors = next(c for c in env.result.assumption_checks if c.assumption_id == "errors")
    assert errors.finding == "evidence_against"


def test_inventory_stock_flow_recovers_production_and_loss(tmp_path: Path) -> None:
    rng = np.random.default_rng(3)
    n = 60
    t = np.arange(n, dtype=float)
    demand = 40 + 10 * np.sin(t / 5)
    p_true, loss_true = 50.0, 0.02
    sim = simulate(
        SimulateRequest(
            template="inventory_stock_flow",
            state_unit="units",
            parameters={
                "production": {"value": p_true, "unit": "units/day"},
                "loss": {"value": loss_true, "unit": "1/day"},
            },
            initial=300,
            horizon=n - 1,
            points=n,
            demand=list(zip(t.tolist(), demand.tolist(), strict=True)),
            solver={"rtol": 1e-10, "atol": 1e-10},
        )
    )
    stock = np.asarray(sim.values) + rng.normal(0, 1.0, n)
    path, schema = write_table(
        tmp_path / "inv.parquet",
        {"t": (F, t.tolist()), "stock": (F, stock.tolist()), "demand": (F, demand.tolist())},
    )
    cfg = {
        "template": "inventory_stock_flow",
        "time_column": "t",
        "state_column": "stock",
        "driver_column": "demand",
        "state_unit": "units",
        "parameters": {
            "production": {"value": 30, "unit": "units/day", "fit": True, "lower": 0, "upper": 500},
            "loss": {"value": 0.1, "unit": "1/day", "fit": True, "lower": 0, "upper": 1},
        },
        "holdout_fraction": 0.2,
    }
    env = run(tmp_path, "mech.fit", path, schema, cfg)
    est = {e.name.split(" ")[0]: e for e in env.result.estimates}
    assert est["production"].ci_low < p_true < est["production"].ci_high
    assert est["loss"].ci_low < loss_true < est["loss"].ci_high
    assert est["production"].unit == "units/day"


def test_fit_refusals(tmp_path: Path) -> None:
    path, schema = _decay_data(tmp_path)
    for override, code in (
        (
            {
                "state_unit": "mg",
                "parameters": {
                    "k": {"value": 0.1, "unit": "1/day", "fit": True},
                    "x_inf": {"value": 0, "unit": "mg"},
                },
            },
            "unit_mismatch",
        ),  # the column declares '%'
        (
            {
                "parameters": {
                    "k": {"value": 0.1, "unit": "1/s", "fit": True, "lower": 0.2, "upper": 1},
                    "x_inf": {"value": 0, "unit": "%"},
                }
            },
            "parameter_out_of_bounds",
        ),
        ({"template": "inventory_stock_flow"}, "invalid_config"),
    ):
        with pytest.raises(EngineError) as exc:
            run(tmp_path, "mech.fit", path, schema, {**FIT, **override})
        assert exc.value.code == code, override


def test_mechanistic_api_templates_and_simulation(client: Any) -> None:
    templates = {t["id"]: t for t in client.get("/api/v1/mechanistic/templates").json()}
    assert set(templates) == {"first_order_decay", "inventory_stock_flow"}
    assert templates["first_order_decay"]["analytic_solution"] is True
    body = {
        "template": "first_order_decay",
        "state_unit": "%",
        "parameters": DECAY,
        "initial": 100,
        "horizon": 10,
        "points": 11,
    }
    res = client.post("/api/v1/mechanistic/simulate", json=body)
    assert res.status_code == 200 and res.json()["max_abs_error_vs_analytic"] < 1e-3  # rtol 1e-6
    bad = client.post(
        "/api/v1/mechanistic/simulate",
        json={**body, "parameters": {**DECAY, "k": {"value": 1, "unit": "m"}}},
    )
    assert bad.status_code == 422 and bad.json()["code"] == "unit_error"
