"""P6 gate (engine): known optima verified independently of the solver (duality certificates
for LPs, brute-force enumeration for small integer problems), infeasible / unbounded /
time-limit handling, the independent feasibility check, budget sweeps through the solver,
and Monte Carlo against analytic means, variances and violation probabilities."""

from __future__ import annotations

import itertools
import math
from typing import Any

import numpy as np
import pytest
from scipy.stats import norm

from axiom_engine.contracts.optimization import (
    Change,
    MonteCarloRequest,
    OptimizationModel,
    SolveOptions,
)
from axiom_engine.errors import EngineError
from axiom_engine.optimization import solver as solver_mod
from axiom_engine.optimization.solver import apply_changes, solve, sweep
from axiom_engine.optimization.templates import build
from axiom_engine.optimization.uncertainty import run

OPT = SolveOptions()


def model(
    obj: dict[str, float],
    sense: str,
    cons: list[tuple[dict[str, float], str, float]],
    kinds: dict[str, str] | None = None,
    upper: dict[str, float] | None = None,
) -> OptimizationModel:
    return OptimizationModel.model_validate(
        {
            "name": "t",
            "objective": {"sense": sense, "terms": obj},
            "variables": [
                {
                    "name": n,
                    "kind": (kinds or {}).get(n, "continuous"),
                    "upper": (upper or {}).get(n),
                }
                for n in obj
            ],
            "constraints": [
                {"name": f"c{i}", "terms": t, "op": op, "rhs": r}
                for i, (t, op, r) in enumerate(cons)
            ],
        }
    )


WYNDOR = model(
    {"x1": 3, "x2": 5},
    "max",
    [({"x1": 1}, "<=", 4), ({"x2": 2}, "<=", 12), ({"x1": 3, "x2": 2}, "<=", 18)],
)


def certify_max_lp(m: OptimizationModel, r: Any) -> None:
    """Strong duality for max c·x s.t. A x ≤ b, x ≥ 0: y ≥ 0, Aᵀy ≥ c, b·y = c·x."""
    names = [v.name for v in m.variables]
    A = np.array([[c.terms.get(n, 0.0) for n in names] for c in m.constraints])  # noqa: N806
    b = np.array([c.rhs for c in m.constraints])
    cvec = np.array([m.objective.terms.get(n, 0.0) for n in names])
    x = np.array([v.value for v in r.variables])
    y = np.array([c.shadow_price for c in r.constraints])
    assert np.all(A @ x <= b + 1e-9) and np.all(x >= -1e-9)
    assert np.all(y >= -1e-9) and np.all(A.T @ y >= cvec - 1e-9)
    assert b @ y == pytest.approx(cvec @ x, rel=1e-9)
    assert np.allclose(y * (b - A @ x), 0, atol=1e-9)  # complementary slackness


def test_textbook_lp_optimum_and_duality_certificate() -> None:
    r = solve(WYNDOR)
    assert (r.status, r.problem_class, r.recommendation_allowed) == ("optimal", "LP", True)
    assert r.objective_value == pytest.approx(36.0)  # Hillier & Lieberman, Wyndor Glass
    assert [v.value for v in r.variables] == pytest.approx([2.0, 6.0])
    assert [c.shadow_price for c in r.constraints] == pytest.approx([0.0, 1.5, 1.0])
    assert [c.binding for c in r.constraints] == [False, True, True]
    assert r.max_violation == pytest.approx(0.0, abs=1e-12)
    certify_max_lp(WYNDOR, r)


def test_random_lps_carry_duality_certificates() -> None:
    rng = np.random.default_rng(3)
    for _ in range(20):
        n, k = rng.integers(2, 8), rng.integers(2, 8)
        A = rng.uniform(0.1, 5, (k, n))  # noqa: N806
        b = rng.uniform(10, 50, k)
        c = rng.uniform(1, 10, n)
        m = model(
            {f"x{j}": float(c[j]) for j in range(n)},
            "max",
            [({f"x{j}": float(A[i, j]) for j in range(n)}, "<=", float(b[i])) for i in range(k)],
        )
        r = solve(m)
        assert r.status == "optimal"
        certify_max_lp(m, r)


def test_integer_allocation_matches_brute_force() -> None:
    values = [12, 7, 9, 15, 4, 11, 8, 6]
    weights = [5, 3, 4, 7, 2, 5, 4, 3]
    budget = 16
    spec = {
        "template": "resource_allocation",
        "activities": [
            {
                "name": f"project {i}",
                "value": v,
                "usage": {"budget": w},
                "max_qty": 1,
                "integer": True,
            }
            for i, (v, w) in enumerate(zip(values, weights, strict=True))
        ],
        "resources": [{"name": "budget", "capacity": budget, "unit": "k$"}],
    }
    r = solve(build(spec))
    best = max(
        sum(v for v, s in zip(values, pick, strict=True) if s)
        for pick in itertools.product([0, 1], repeat=8)
        if sum(w for w, s in zip(weights, pick, strict=True) if s) <= budget
    )
    assert (r.status, r.problem_class) == ("optimal", "MILP")
    assert r.objective_value == best  # brute force over all 256 selections
    assert all(v.value in (0.0, 1.0) for v in r.variables)
    assert r.gap is not None and r.gap <= OPT.mip_rel_gap


def test_transportation_template_certificate() -> None:
    spec = {
        "template": "transportation",
        "supply": {"A": 20, "B": 30},
        "demand": {"X": 10, "Y": 25, "Z": 15},
        "cost": {"A": {"X": 8, "Y": 6, "Z": 10}, "B": {"X": 9, "Y": 12, "Z": 13}},
    }
    m = build(spec)
    r = solve(m)
    # Brute force over the 2 free flows (balanced 2×3: x_AX, x_AY determine the rest).
    best = math.inf
    for ax in range(0, 11):
        for ay in range(0, 21 - ax):
            az = 20 - ax - ay
            bx, by, bz = 10 - ax, 25 - ay, 15 - az
            if min(az, bx, by, bz) < 0 or az > 15:
                continue
            best = min(best, 8 * ax + 6 * ay + 10 * az + 9 * bx + 12 * by + 13 * bz)
    assert r.status == "optimal" and r.objective_value == pytest.approx(best)
    assert all(c.violation <= 1e-9 for c in r.constraints)


def test_scheduling_respects_availability_and_matches_brute_force() -> None:
    spec = {
        "template": "scheduling",
        "workers": {"ana": 100, "ben": 80, "cy": 120},
        "shifts": {"mon": 2, "tue": 1},
        "max_shifts_per_worker": 1,
        "unavailable": [["ben", "tue"]],
    }
    m = build(spec)
    r = solve(m)
    val = {v.description: v.value for v in r.variables}
    assert val["ben works tue"] == 0.0
    rates = {"ana": 100, "ben": 80, "cy": 120}
    pairs = [(w, s) for w in rates for s in ("mon", "tue") if (w, s) != ("ben", "tue")]
    best = math.inf
    for pick in itertools.product([0, 1], repeat=len(pairs)):
        chosen = [p for p, k in zip(pairs, pick, strict=True) if k]
        cover = {s: sum(1 for _, t in chosen if t == s) for s in ("mon", "tue")}
        per = {w: sum(1 for v, _ in chosen if v == w) for w in rates}
        if cover["mon"] >= 2 and cover["tue"] >= 1 and max(per.values()) <= 1:
            best = min(best, sum(rates[w] for w, _ in chosen))
    assert r.objective_value == best == 300


@pytest.mark.parametrize(
    ("m", "status"),
    [
        (model({"x": 1}, "min", [({"x": 1}, "<=", -1)]), "infeasible"),
        (model({"x": 1}, "max", [({"x": 1}, ">=", 1)]), "unbounded"),
        (
            model(
                {"x": 1, "y": 1},
                "max",
                [({"x": 1, "y": -1}, "<=", 0)],
                {"x": "integer", "y": "integer"},
            ),
            "unbounded",
        ),
        (
            model(
                {"x": 1}, "min", [({"x": 1}, ">=", 2.5), ({"x": 1}, "<=", 2.7)], {"x": "integer"}
            ),
            "infeasible",
        ),
    ],
)
def test_infeasible_and_unbounded_give_no_recommendation(m: OptimizationModel, status: str) -> None:
    r = solve(m)
    assert r.status == status
    assert not r.recommendation_allowed and r.variables == [] and r.objective_value is None


def market_split(seed: int = 7, m: int = 4, n: int = 40) -> OptimizationModel:
    """Cornuéjols–Dawande market split: notoriously hard for branch and bound."""
    rng = np.random.default_rng(seed)
    a = rng.integers(0, 100, (m, n))
    return model(
        {f"x{j}": 0.0 for j in range(n)},
        "min",
        [
            ({f"x{j}": float(a[i, j]) for j in range(n)}, "==", float(a[i].sum() // 2))
            for i in range(m)
        ],
        {f"x{j}": "binary" for j in range(n)},
    )


def test_time_limit_is_reported_not_hidden() -> None:
    r = solve(market_split(), SolveOptions(time_limit_s=0.5))
    assert r.status in {"time_limit", "feasible", "optimal", "infeasible"}
    assert r.runtime_s < 0.5 + 5
    if r.status == "time_limit":
        assert not r.recommendation_allowed and r.variables == []
        assert any("before any feasible solution" in n for n in r.notes)
    if r.status == "feasible":
        assert r.recommendation_allowed and r.best_bound is not None and r.gap is not None
        assert any("not proven optimal" in n for n in r.notes)


def test_time_limit_with_incumbent_reports_gap(monkeypatch: pytest.MonkeyPatch) -> None:
    """A deterministic stand-in for HiGHS stopping at the limit with an incumbent."""
    real = solver_mod.solve

    class Fake:
        status, message = 1, "Time limit reached. (HiGHS Status 13)"
        x = np.array([1.0, 0.0])
        mip_gap, mip_dual_bound, mip_node_count = 0.25, -8.0, 42

    import scipy.optimize

    monkeypatch.setattr(scipy.optimize, "milp", lambda *a, **k: Fake())
    m = model(
        {"a": 6, "b": 8}, "max", [({"a": 1, "b": 1}, "<=", 1)], {"a": "binary", "b": "binary"}
    )
    r = real(m)
    assert (
        r.status,
        r.recommendation_allowed,
        r.objective_value,
        r.best_bound,
        r.gap,
        r.nodes,
    ) == ("feasible", True, 6.0, 8.0, 0.25, 42)


def test_independent_check_rejects_an_infeasible_vector(monkeypatch: pytest.MonkeyPatch) -> None:
    class Bad:
        status, message, x = 0, "Optimal (fake)", np.array([3.0, 3.0])
        mip_gap, mip_dual_bound, mip_node_count = 0.0, -6.0, 1

    import scipy.optimize

    monkeypatch.setattr(scipy.optimize, "milp", lambda *a, **k: Bad())
    m = model(
        {"a": 1, "b": 1}, "max", [({"a": 1, "b": 1}, "<=", 2)], {"a": "integer", "b": "integer"}
    )
    r = solve(m)
    assert r.status == "error" and not r.recommendation_allowed and r.variables == []
    assert r.max_violation == pytest.approx((6 - 2) / 3) and any(
        "independent check" in n for n in r.notes
    )


def test_budget_change_acts_through_the_solver() -> None:
    spec = {
        "template": "resource_allocation",
        "activities": [
            {"name": "ads", "value": 3, "usage": {"budget": 2}, "max_qty": 10},
            {"name": "events", "value": 5, "usage": {"budget": 4, "staff": 1}, "max_qty": 6},
        ],
        "resources": [{"name": "budget", "capacity": 20}, {"name": "staff", "capacity": 4}],
    }
    m = build(spec)
    pts = sweep(
        m, Change(target="rhs", constraint="cap_budget", value=0), [0, 10, 20, 40, 100], OPT
    )
    obj = [p["objective"] for p in pts]
    assert obj == pytest.approx([0, 15, 30, 50, 50])  # budget binds, then staff/max_qty bind
    assert pts[1]["decision"] != pts[3]["decision"]
    for p in pts:  # each point is an independent solve of a changed model
        assert p["objective"] == pytest.approx(
            solve(
                apply_changes(m, [Change(target="rhs", constraint="cap_budget", value=p["value"])])
            ).objective_value
        )
    with pytest.raises(EngineError) as exc:
        apply_changes(m, [Change(target="rhs", constraint="nope", value=1)])
    assert exc.value.code == "unknown_constraint"


# --- Monte Carlo ------------------------------------------------------------------------
PORTFOLIO = model(
    {"a": 1.0, "b": 1.0},
    "max",
    [({"a": 1, "b": 1}, "<=", 10), ({"a": 1}, "<=", 4)],
    upper={"a": 4, "b": 6},
)


def mc(inputs: list[dict[str, Any]], **kw: Any) -> Any:
    return run(PORTFOLIO, MonteCarloRequest.model_validate({"inputs": inputs, **kw}), OPT)


NORMAL_INPUTS = [
    {
        "name": "ret_a",
        "target": {"target": "objective_coef", "variable": "a", "value": 0},
        "distribution": {"kind": "normal", "mean": 1.2, "sd": 0.3},
    },
    {
        "name": "ret_b",
        "target": {"target": "objective_coef", "variable": "b", "value": 0},
        "distribution": {"kind": "normal", "mean": 0.9, "sd": 0.5},
    },
]


def test_monte_carlo_matches_analytic_mean_and_variance() -> None:
    res = mc(NORMAL_INPUTS, samples=200_000, seed=11)
    x = np.array([4.0, 6.0])  # base optimum (coefficients 1, 1; any optimum on the face is valid)
    assert any("a = 4" in n and "b = 6" in n for n in res.notes)
    mean = 1.2 * 4 + 0.9 * 6
    var = (0.3 * 4) ** 2 + (0.5 * 6) ** 2
    assert abs(res.objective.mean - mean) < 4 * res.objective.mc_se_mean
    assert res.objective.sd**2 == pytest.approx(var, rel=0.02)
    assert res.objective.p50 == pytest.approx(mean, abs=0.05)
    assert res.objective.p95 == pytest.approx(mean + norm.ppf(0.95) * math.sqrt(var), rel=0.02)
    assert x @ [1.2, 0.9] == pytest.approx(mean)

    corr = mc(NORMAL_INPUTS, samples=200_000, seed=11, correlation=[[1, 0.6], [0.6, 1]])
    var_c = var + 2 * 0.6 * (0.3 * 4) * (0.5 * 6)
    assert corr.objective.sd**2 == pytest.approx(var_c, rel=0.02)


def test_monte_carlo_is_reproducible_by_seed() -> None:
    a, b, c = (mc(NORMAL_INPUTS, samples=2_000, seed=s) for s in (5, 5, 6))
    assert a == b and a.objective != c.objective and a.seed == 5


def test_violation_probability_matches_analytic() -> None:
    inputs = [
        {
            "name": "cap",
            "target": {"target": "rhs", "constraint": "c0", "value": 0},
            "distribution": {"kind": "normal", "mean": 10.5, "sd": 1.0},
        }
    ]
    res = mc(inputs, samples=100_000, seed=2)
    row = next(r for r in res.constraint_violation if r["constraint"] == "c0")
    truth = norm.cdf((10 - 10.5) / 1.0)  # decision uses 10 units; violated when cap < 10
    assert row["ci_low"] <= truth <= row["ci_high"]
    assert abs(row["probability"] - truth) < 0.01


def test_reoptimize_mode_counts_statuses() -> None:
    inputs = [
        {
            "name": "cap_a",
            "target": {"target": "rhs", "constraint": "c1", "value": 0},
            "distribution": {"kind": "uniform", "low": -2, "high": 4},
        }
    ]
    res = mc(inputs, mode="reoptimize", samples=300, seed=1)
    assert sum(res.statuses.values()) == 300
    assert (
        set(res.statuses) <= {"optimal", "infeasible"} and res.statuses["infeasible"] > 0
    )  # cap < 0 is infeasible with a ≥ 0
    assert res.objective.n == res.statuses["optimal"]


def test_invalid_uncertainty_inputs_are_refused() -> None:
    bad_corr = [[1, 0.9, 0.9], [0.9, 1, -0.9], [0.9, -0.9, 1]]
    three = [
        *NORMAL_INPUTS,
        {
            "name": "cap",
            "target": {"target": "rhs", "constraint": "c0", "value": 0},
            "distribution": {"kind": "fixed", "value": 10},
        },
    ]
    with pytest.raises(EngineError) as exc:
        mc(three, correlation=bad_corr)
    assert exc.value.code == "invalid_correlation"
    with pytest.raises(EngineError) as exc:
        mc(
            [
                {
                    **NORMAL_INPUTS[0],
                    "target": {"target": "objective_coef", "variable": "zz", "value": 0},
                }
            ]
        )
    assert exc.value.code == "unknown_variable"
    with pytest.raises(ValueError):
        MonteCarloRequest.model_validate(
            {"inputs": NORMAL_INPUTS, "mode": "reoptimize", "samples": 5_000}
        )
    with pytest.raises(ValueError):
        MonteCarloRequest.model_validate(
            {
                "inputs": [
                    {
                        **NORMAL_INPUTS[0],
                        "distribution": {"kind": "triangular", "low": 3, "mode": 1, "high": 2},
                    }
                ]
            }
        )


def test_wilson_interval_edges_are_exact() -> None:
    from axiom_engine.optimization.uncertainty import _wilson

    z = 1.959963984540054
    assert _wilson(0, 2000) == (0.0, pytest.approx(z * z / (2000 + z * z)))
    lo, hi = _wilson(50, 50)
    assert hi == 1.0 and lo == pytest.approx(50 / (50 + z * z))
    lo, hi = _wilson(1, 2000)  # interior: general formula
    assert 0 < lo < 1 / 2000 < hi


def test_reports_have_no_negative_zero() -> None:
    r = solve(WYNDOR)
    values = (
        [v.value for v in r.variables]
        + [v.reduced_cost for v in r.variables]
        + [c.shadow_price for c in r.constraints]
    )
    assert all(math.copysign(1.0, v) > 0 for v in values if v == 0)
