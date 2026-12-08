"""P5A gate: identification on textbook graphs, known ground-truth effects (confounded,
randomized, mediated, heterogeneous), not-identified graphs, DiD with a known effect and a
parallel-trends violation, and refusals.

Predeclared tolerances (n = 5000 unless stated): |estimate − truth| < 0.15 and the reported
95% interval contains the truth. DiD (200 units × 6 periods): |estimate − 3| < 0.2.
"""

from __future__ import annotations

import datetime as dt
from pathlib import Path
from typing import Any

import numpy as np
import pytest

from axiom_engine.causal.graph import CausalGraph, identify
from axiom_engine.errors import EngineError
from tests.ml.helpers import D, F, I, S
from tests.stats.helpers import run, table, write_table

TOL = 0.15
ALL = ["dag_complete", "positivity", "consistency", "model_specification"]
DID_ALL = ["parallel_trends", "no_anticipation", "stable_composition", "no_interference"]


def graph(edges: list[tuple[str, str]], latent: tuple[str, ...] = ()) -> dict[str, Any]:
    names = sorted({a for e in edges for a in e})
    return {
        "nodes": [{"name": n, "observed": n not in latent} for n in names],
        "edges": [{"source": a, "target": b} for a, b in edges],
    }


def confounded(
    tmp: Path, n: int = 5000, seed: int = 1, heterogeneous: bool = False
) -> tuple[Path, Any]:
    rng = np.random.default_rng(seed)
    z = rng.normal(0, 1, n)
    region = rng.choice(["north", "south", "west"], n)
    reff = np.select([region == "south", region == "west"], [1.0, -0.5], 0.0)
    p = 1 / (1 + np.exp(-(0.9 * z + reff)))
    t = rng.random(n) < p
    effect = 2.0 + (z if heterogeneous else 0.0)  # E[z] = 0 ⇒ ATE = 2
    y = effect * t + 1.5 * z + reff + rng.normal(0, 1, n)
    return write_table(
        tmp / "c.parquet",
        {
            "z": (F, z.tolist()),
            "region": (S, region.tolist()),
            "treated": (S, ["yes" if v else "no" for v in t]),
            "y": (F, y.tolist()),
        },
    )


CONF_GRAPH = graph(
    [("z", "treated"), ("z", "y"), ("region", "treated"), ("region", "y"), ("treated", "y")]
)


def ate_cfg(**kw: Any) -> dict[str, Any]:
    return {
        "graph": CONF_GRAPH,
        "treatment": "treated",
        "treated_value": "yes",
        "control_value": "no",
        "outcome": "y",
        "confirmed_assumptions": ALL,
        "bootstrap": 200,
        **kw,
    }


def ate(env: Any) -> Any:
    return next(e for e in env.result.estimates if e.name.startswith("ATE"))


@pytest.mark.parametrize("method", ["regression", "ipw"])
def test_confounded_effect_recovered_within_tolerance(tmp_path: Path, method: str) -> None:
    path, schema = confounded(tmp_path)
    env = run(tmp_path, "causal.ate", path, schema, ate_cfg(method=method))
    est = ate(env)
    assert env.status.value in {"succeeded", "assumption_warning"}
    assert abs(est.value - 2.0) < TOL, est
    assert est.ci_low < 2.0 < est.ci_high
    naive = next(e for e in env.result.estimates if e.name.startswith("unadjusted"))
    assert naive.value - 2.0 > 0.8  # confounding biases the naive contrast upwards
    ident = {r["item"]: r["value"] for r in table(env, "identification")}
    assert ident["identified"] is True and ident["adjustment set"] == "region, z"
    assert {r["check"] for r in table(env, "refutations")} == {
        "placebo treatment (permuted)",
        "random common cause added",
        "random 80% subsets (10)",
    }
    placebo = table(env, "refutations")[0]["estimate"]
    assert abs(placebo) < 0.15
    balance = {r["covariate"]: r for r in table(env, "balance")}
    assert abs(balance["z"]["smd_raw"]) > 0.3 and abs(balance["z"]["smd_weighted"]) < 0.1
    assert any("not proven by the data" in s for s in env.result.interpretation)


def test_heterogeneous_effect_ate_by_g_computation(tmp_path: Path) -> None:
    path, schema = confounded(tmp_path, heterogeneous=True, seed=3)
    est = ate(run(tmp_path, "causal.ate", path, schema, ate_cfg(method="regression")))
    assert abs(est.value - 2.0) < TOL and est.ci_low < 2.0 < est.ci_high


def test_randomized_fixture_needs_no_adjustment(tmp_path: Path) -> None:
    rng = np.random.default_rng(5)
    n = 5000
    t = rng.random(n) < 0.5
    x = rng.normal(0, 1, n)
    y = 1.0 * t + x + rng.normal(0, 1, n)
    path, schema = write_table(
        tmp_path / "r.parquet",
        {"arm": (I, t.astype(int).tolist()), "x": (F, x.tolist()), "y": (F, y.tolist())},
    )
    cfg = {
        "graph": graph([("arm", "y"), ("x", "y")]),
        "treatment": "arm",
        "treated_value": "1",
        "control_value": "0",
        "outcome": "y",
        "confirmed_assumptions": ALL,
    }
    env = run(tmp_path, "causal.ate", path, schema, cfg)
    assert {r["item"]: r["value"] for r in table(env, "identification")}[
        "adjustment set"
    ] == "(empty)"
    est = ate(env)
    assert abs(est.value - 1.0) < TOL and est.ci_low < 1.0 < est.ci_high


def test_total_effect_through_mediator_is_not_blocked(tmp_path: Path) -> None:
    rng = np.random.default_rng(7)
    n = 5000
    z = rng.normal(0, 1, n)
    t = rng.random(n) < 1 / (1 + np.exp(-z))
    m = 0.5 * t + rng.normal(0, 1, n)
    y = 1.0 * t + 2.0 * m + z + rng.normal(0, 1, n)  # total effect = 1 + 2 × 0.5 = 2
    path, schema = write_table(
        tmp_path / "m.parquet",
        {
            "z": (F, z.tolist()),
            "t": (S, ["T" if v else "C" for v in t]),
            "m": (F, m.tolist()),
            "y": (F, y.tolist()),
        },
    )
    g = graph([("z", "t"), ("z", "y"), ("t", "m"), ("m", "y"), ("t", "y")])
    base = {
        "graph": g,
        "treatment": "t",
        "treated_value": "T",
        "control_value": "C",
        "outcome": "y",
        "confirmed_assumptions": ALL,
    }
    est = ate(run(tmp_path, "causal.ate", path, schema, base))
    assert abs(est.value - 2.0) < TOL
    with pytest.raises(
        EngineError
    ) as exc:  # adjusting for the mediator is refused, not silently done
        run(tmp_path, "causal.ate", path, schema, {**base, "adjustment": ["z", "m"]})
    assert (
        exc.value.code == "invalid_adjustment_set"
        and "descendant of the treatment" in exc.value.message
    )


def test_non_identifiable_graph_yields_no_estimate(tmp_path: Path) -> None:
    path, schema = confounded(tmp_path, n=500)
    g = graph([("U", "treated"), ("U", "y"), ("z", "treated"), ("treated", "y")], latent=("U",))
    env = run(tmp_path, "causal.ate", path, schema, ate_cfg(graph=g))
    assert env.status.value == "not_identified"
    est = ate(env)
    assert (
        est.value is None
        and est.ci_low is None
        and "not identified" in (est.undefined_reason or "")
    )
    ident = {r["item"]: r["value"] for r in table(env, "identification")}
    assert ident["unblockable back-door path"] == "treated ← U → y"
    assert env.result.tests == [] and env.result.sample.n_used == 0


@pytest.mark.parametrize(
    ("edges", "latent", "expected"),
    [
        ([("Z", "T"), ("Z", "Y"), ("T", "Y")], (), ["Z"]),
        ([("T", "M"), ("M", "Y"), ("Z", "T"), ("Z", "Y")], (), ["Z"]),
        (
            [("A", "T"), ("A", "C"), ("B", "C"), ("B", "Y"), ("T", "Y")],
            (),
            [],
        ),  # M-bias: do not adjust C
        ([("U", "Z"), ("Z", "T"), ("U", "Y"), ("T", "Y")], ("U",), ["Z"]),
        ([("U", "T"), ("U", "Y"), ("T", "Y")], ("U",), None),
        ([("T", "Y"), ("Y", "C"), ("T", "C")], (), []),  # collider/descendant C excluded
    ],
)
def test_backdoor_identification_textbook_graphs(
    edges: list[tuple[str, str]], latent: tuple[str, ...], expected: list[str] | None
) -> None:
    r = identify(CausalGraph.model_validate(graph(edges, latent)), "T", "Y", None)
    assert (r.adjustment_set if r.identified else None) == expected


def test_collider_adjustment_is_refused_with_open_path() -> None:
    g = CausalGraph.model_validate(
        graph([("A", "T"), ("A", "C"), ("B", "C"), ("B", "Y"), ("T", "Y")])
    )
    with pytest.raises(EngineError) as exc:
        identify(g, "T", "Y", ["C"])
    assert exc.value.details["open_path"] == "T ← A → C ← B → Y"


@pytest.mark.parametrize(
    ("override", "code"),
    [
        ({"confirmed_assumptions": ["positivity"]}, "assumptions_not_confirmed"),
        ({"graph": graph([("q", "treated"), ("q", "y"), ("treated", "y")])}, "invalid_graph"),
        ({"graph": graph([("z", "treated"), ("treated", "y"), ("y", "z")])}, "graph_cycle"),
        ({"treated_value": "maybe"}, "treatment_not_binary"),
        ({"method": "regression", "trim": [0.05, 0.95]}, "invalid_config"),
    ],
)
def test_causal_refusals(tmp_path: Path, override: dict[str, Any], code: str) -> None:
    path, schema = confounded(tmp_path, n=300)
    with pytest.raises(EngineError) as exc:
        run(tmp_path, "causal.ate", path, schema, ate_cfg(**override))
    assert exc.value.code == code


def test_ipw_trimming_reports_changed_estimand(tmp_path: Path) -> None:
    path, schema = confounded(tmp_path)
    env = run(tmp_path, "causal.ate", path, schema, ate_cfg(method="ipw", trim=[0.1, 0.9]))
    est = ate(env)
    assert est.name == "ATE (overlap population)" and abs(est.value - 2.0) < 0.25
    assert any("trimmed" in x.reason for x in env.result.sample.exclusions)


def panel(tmp: Path, extra_trend: float = 0.0, seed: int = 11) -> tuple[Path, Any]:
    rng = np.random.default_rng(seed)
    units, periods = 200, 6
    rows: dict[str, list[Any]] = {"unit": [], "group": [], "month": [], "sales": []}
    ufe = rng.normal(0, 2, units)
    tfe = [0.0, 0.5, 1.2, 1.0, 1.8, 2.5]
    for u in range(units):
        treated = u < units // 2
        for p in range(periods):
            post = p >= 3
            y = (
                10
                + ufe[u]
                + tfe[p]
                + (1.0 if treated else 0.0)
                + (3.0 if treated and post else 0.0)
                + (extra_trend * p if treated else 0.0)
                + rng.normal(0, 1)
            )
            rows["unit"].append(f"u{u}")
            rows["group"].append("pilot" if treated else "control")
            rows["month"].append(dt.date(2024, p + 1, 1))
            rows["sales"].append(float(y))
    return write_table(
        tmp / "p.parquet",
        {
            "unit": (S, rows["unit"]),
            "group": (S, rows["group"]),
            "month": (D, rows["month"]),
            "sales": (F, rows["sales"]),
        },
    )


DID = {
    "outcome": "sales",
    "group": "group",
    "treated_value": "pilot",
    "time": "month",
    "post_start": "2024-04-01",
    "unit": "unit",
    "confirmed_assumptions": DID_ALL,
}


def test_did_recovers_known_effect(tmp_path: Path) -> None:
    path, schema = panel(tmp_path)
    env = run(tmp_path, "causal.did", path, schema, DID)
    est = env.result.estimates[0]
    assert abs(est.value - 3.0) < 0.2 and est.ci_low < 3.0 < est.ci_high
    m = {r["group"]: r for r in table(env, "means_2x2")}
    assert est.value == pytest.approx(
        m["treated"]["post − pre"] - m["comparison"]["post − pre"], rel=1e-10
    )
    pt = next(c for c in env.result.assumption_checks if c.assumption_id == "parallel_trends")
    assert pt.finding == "no_evidence_against" and "does not establish" in pt.note
    assert "cluster-robust by 'unit' (200 clusters)" in (est.ci_method or "")


def test_did_flags_differential_pre_trends(tmp_path: Path) -> None:
    path, schema = panel(tmp_path, extra_trend=0.6)
    env = run(tmp_path, "causal.did", path, schema, DID)
    pt = next(c for c in env.result.assumption_checks if c.assumption_id == "parallel_trends")
    assert pt.finding == "evidence_against" and env.status.value == "assumption_warning"


def test_did_refusals(tmp_path: Path) -> None:
    path, schema = panel(tmp_path)
    for override, code in (
        ({"confirmed_assumptions": []}, "assumptions_not_confirmed"),
        ({"post_start": "2030-01-01"}, "did_cells_empty"),
        ({"post_start": "soon"}, "invalid_config"),
    ):
        with pytest.raises(EngineError) as exc:
            run(tmp_path, "causal.did", path, schema, {**DID, **override})
        assert exc.value.code == code
