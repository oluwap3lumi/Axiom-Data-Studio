"""desc.summary and desc.outliers: NIST certified values, hand calculations, cross-library
comparisons, property tests, undefined cases and errors.

Tolerances: hand-calculated values are compared to 1e-12 relative; cross-library
comparisons (SciPy/NumPy/statsmodels, different algorithms) to 1e-9 relative; NIST values by
log relative error (LRE, correct significant digits).
"""

from __future__ import annotations

import math
from pathlib import Path

import numpy as np
import pytest
from hypothesis import given, settings
from hypothesis import strategies as st
from scipy import stats as sps

from axiom_engine.contracts.schema import LogicalType
from axiom_engine.contracts.stats import StatEnvelope
from axiom_engine.errors import EngineError
from axiom_engine.stats import numeric as num
from tests.stats.helpers import (
    NIST,
    certified_number,
    nist_certified,
    nist_data,
    run,
    table,
    write_table,
)

F, INT, S = LogicalType.FLOAT, LogicalType.INTEGER, LogicalType.STRING
REL = 1e-12
XLIB = 1e-9

# Minimum LRE (significant digits) per NIST dataset, at least one digit below the lowest
# value observed (CPU-specific SIMD/BLAS paths change the last digits between machines).
# NumAcc3/4 (9-digit values differing in the last place) are limited by the float64
# representation of the inputs; observed SD LRE 9.46 / 8.25. Other SDs observed ≥ 13.1.
MIN_LRE = {"univ_NumAcc3": (14, 8.4), "univ_NumAcc4": (14, 7.2)}


def summary(tmp_path: Path, values: list[float | None], **cfg: object) -> dict[str, object]:
    p, s = write_table(tmp_path / "t.parquet", {"x": (F, values)})
    env = run(tmp_path, "desc.summary", p, s, {"variables": [{"column": "x"}], **cfg})
    return table(env, "summary")[0]


@pytest.mark.parametrize("name", sorted(f.name for f in NIST.glob("univ_*.dat")))
def test_nist_univariate_certified_values(tmp_path: Path, name: str) -> None:
    ys = [r[0] for r in nist_data(name)]
    cert = nist_certified(name)
    mean = certified_number(cert, r"ybar")
    sd = certified_number(cert, r"\(denom\. = n-1\)\s+s")
    row = summary(tmp_path, ys)
    min_mean, min_sd = MIN_LRE.get(Path(name).stem, (14, 12.0))
    assert row["n"] == len(ys)
    assert num.lre(float(row["mean"]), mean) >= min_mean  # type: ignore[arg-type]
    assert num.lre(float(row["sd"]), sd) >= min_sd  # type: ignore[arg-type]


def test_hand_calculated_summary(tmp_path: Path) -> None:
    # x = 2,4,4,4,5,5,7,9: mean 5, Σ(x-5)² = 32, median 4.5, Q1 (type 7) 4, Q3 5.5, MAD 0.5
    r = summary(tmp_path, [2, 4, 4, 4, 5, 5, 7, 9])
    assert r["n"] == 8 and r["mean"] == 5.0 and r["sum"] == 40.0
    assert math.isclose(r["variance"], 32 / 7, rel_tol=REL)  # type: ignore[arg-type]
    assert math.isclose(r["sd"], math.sqrt(32 / 7), rel_tol=REL)  # type: ignore[arg-type]
    assert (r["min"], r["q1"], r["median"], r["q3"], r["max"]) == (2.0, 4.0, 4.5, 5.5, 9.0)
    assert r["iqr"] == 1.5 and r["range"] == 7.0 and r["mad"] == 0.5
    se = math.sqrt(32 / 7) / math.sqrt(8)
    t = sps.t.ppf(0.975, 7)
    assert math.isclose(r["se_mean"], se, rel_tol=REL)  # type: ignore[arg-type]
    assert math.isclose(r["ci_low"], 5 - t * se, rel_tol=REL)  # type: ignore[arg-type]
    assert math.isclose(r["cv"], math.sqrt(32 / 7) / 5, rel_tol=REL)  # type: ignore[arg-type]
    pop = summary(tmp_path, [2, 4, 4, 4, 5, 5, 7, 9], convention="population")
    assert pop["sd"] == 2.0 and pop["variance"] == 4.0
    assert pop["ci_low"] is None and pop["se_mean"] is None


def test_shape_matches_scipy_for_both_conventions(tmp_path: Path) -> None:
    rng = np.random.default_rng(7)
    x = rng.gamma(2.0, 3.0, 500).tolist()
    r = summary(tmp_path, x)
    assert math.isclose(r["skewness"], sps.skew(x, bias=False), rel_tol=XLIB)  # type: ignore[arg-type]
    assert math.isclose(
        r["excess_kurtosis"],  # type: ignore[arg-type]
        sps.kurtosis(x, bias=False),
        rel_tol=XLIB,
    )
    p = summary(tmp_path, x, convention="population")
    assert math.isclose(p["skewness"], sps.skew(x, bias=True), rel_tol=XLIB)  # type: ignore[arg-type]
    assert math.isclose(p["excess_kurtosis"], sps.kurtosis(x), rel_tol=XLIB)  # type: ignore[arg-type]


@pytest.mark.parametrize("method", ["linear", "hazen", "weibull", "median_unbiased"])
def test_quantile_methods_match_numpy(tmp_path: Path, method: str) -> None:
    rng = np.random.default_rng(3)
    x = rng.normal(10, 2, 37).round(3).tolist()
    ps = [0.0, 0.01, 0.1, 0.25, 0.5, 0.9, 0.99, 1.0]
    p, s = write_table(tmp_path / "q.parquet", {"x": (F, x)})
    env = run(
        tmp_path,
        "desc.summary",
        p,
        s,
        {"variables": [{"column": "x"}], "quantile_method": method, "quantiles": ps},
    )
    got = [r["value"] for r in table(env, "quantiles")]
    np.testing.assert_allclose(got, np.quantile(x, ps, method=method), rtol=REL)  # type: ignore[call-overload]


@settings(max_examples=60, deadline=None)
@given(
    data=st.lists(
        st.tuples(
            st.floats(-1e6, 1e6, allow_nan=False, allow_infinity=False),
            st.integers(0, 5),
        ),
        min_size=1,
        max_size=40,
    ),
    method=st.sampled_from(["linear", "hazen", "weibull", "median_unbiased"]),
)
def test_frequency_weights_equal_expanded_data(
    data: list[tuple[float, int]], method: num.QuantileMethod
) -> None:
    """Property: frequency-weighted statistics equal unweighted statistics of the expansion."""
    x = np.array([v for v, _ in data])
    w = np.array([c for _, c in data], dtype=float)
    expanded = np.repeat(x, w.astype(int))
    if expanded.size == 0:
        return
    ps = [0.1, 0.25, 0.5, 0.75, 0.9]
    np.testing.assert_allclose(
        num.quantiles(x, ps, method, w),
        np.quantile(expanded, ps, method=method),
        rtol=1e-9,
        atol=1e-9,
    )
    keep = w > 0
    m = num.moments(x[keep], w[keep])
    me = num.moments(expanded)
    assert math.isclose(m.mean, me.mean, rel_tol=1e-9, abs_tol=1e-6)
    assert math.isclose(m.m2, me.m2, rel_tol=1e-7, abs_tol=1e-3)
    assert m.n == expanded.size


@settings(max_examples=40, deadline=None)
@given(
    xs=st.lists(st.floats(-1e3, 1e3, allow_nan=False), min_size=2, max_size=50),
    shift=st.floats(-1e4, 1e4, allow_nan=False),
)
def test_variance_is_shift_invariant_and_nonnegative(xs: list[float], shift: float) -> None:
    a = num.variance(num.moments(xs), "sample", None)[0]
    b = num.variance(num.moments([v + shift for v in xs]), "sample", None)[0]
    assert a is not None and b is not None and a >= 0
    assert math.isclose(a, b, rel_tol=1e-6, abs_tol=1e-6)


def test_frequency_weighted_summary_through_method(tmp_path: Path) -> None:
    p, s = write_table(
        tmp_path / "w.parquet", {"x": (F, [1.0, 2.0, 3.0, 10.0]), "w": (INT, [2, 1, 3, 0])}
    )
    env = run(tmp_path, "desc.summary", p, s, {"variables": [{"column": "x"}], "weight": "w"})
    r = table(env, "summary")[0]
    expanded = [1.0, 1.0, 2.0, 3.0, 3.0, 3.0]
    assert r["n"] == 6 and math.isclose(r["mean"], np.mean(expanded), rel_tol=REL)  # type: ignore[arg-type]
    assert math.isclose(r["sd"], np.std(expanded, ddof=1), rel_tol=REL)  # type: ignore[arg-type]
    assert r["median"] == float(np.median(expanded)) and r["max"] == 3.0  # zero weight excluded
    assert {"reason": "weight 'w' is 0", "count": 1} in [
        e.model_dump() for e in env.result.sample.exclusions
    ]


def test_analytic_weights(tmp_path: Path) -> None:
    x, w = [1.0, 2.0, 4.0], [1.0, 2.0, 0.5]
    p, s = write_table(tmp_path / "a.parquet", {"x": (F, x), "w": (F, w)})
    env = run(
        tmp_path,
        "desc.summary",
        p,
        s,
        {"variables": [{"column": "x"}], "weight": "w", "weight_type": "analytic"},
    )
    r = table(env, "summary")[0]
    xa, wa = np.array(x), np.array(w)
    mean = float(np.sum(wa * xa) / np.sum(wa))
    v1, v2 = wa.sum(), (wa**2).sum()
    var = float(np.sum(wa * (xa - mean) ** 2) / (v1 - v2 / v1))
    assert r["n"] == 3 and math.isclose(r["mean"], mean, rel_tol=REL)  # type: ignore[arg-type]
    assert math.isclose(r["variance"], var, rel_tol=REL)  # type: ignore[arg-type]
    assert math.isclose(r["n_eff"], v1**2 / v2, rel_tol=REL)  # type: ignore[arg-type]
    assert r["median"] is None and r["se_mean"] is None and r["skewness"] is None
    reasons = {u["statistic"]: u["reason"] for u in table(env, "undefined")}
    assert "analytic" in reasons["median"] and "survey design" in reasons["se_mean"]
    # statsmodels DescrStatsW (reliability weights via ddof) as an independent check
    from statsmodels.stats.weightstats import DescrStatsW

    d = DescrStatsW(xa, weights=wa)
    assert math.isclose(r["mean"], d.mean, rel_tol=XLIB)  # type: ignore[arg-type]


def test_undefined_values_are_null_with_reasons(tmp_path: Path) -> None:
    p, s = write_table(
        tmp_path / "u.parquet",
        {
            "one": (F, [5.0, None, None]),
            "const": (F, [3.0, 3.0, 3.0]),
            "neg": (F, [-1.0, -2.0, 0.0]),
        },
    )
    env = run(
        tmp_path,
        "desc.summary",
        p,
        s,
        {"variables": [{"column": "one"}, {"column": "const"}, {"column": "neg"}]},
    )
    rows = {r["variable"]: r for r in table(env, "summary")}
    reasons = {(u["variable"], u["statistic"]): u["reason"] for u in table(env, "undefined")}
    assert rows["one"]["n"] == 1 and rows["one"]["mean"] == 5.0 and rows["one"]["sd"] is None
    assert "at least 2" in reasons[("one", "sd")]
    assert rows["const"]["sd"] == 0.0 and rows["const"]["skewness"] is None
    assert "zero variance" in reasons[("const", "skewness")]
    assert rows["neg"]["cv"] is None and "non-positive" in reasons[("neg", "cv")]
    assert rows["one"]["n_missing"] == 2
    # no fabricated zeros anywhere: every null has a reason
    for r in rows.values():
        for k, v in r.items():
            if v is None:
                assert (r["variable"], k) in reasons


def test_interval_scale_has_no_cv(tmp_path: Path) -> None:
    p, s = write_table(tmp_path / "c.parquet", {"temp_c": (F, [10.0, 20.0, 30.0])})
    env = run(
        tmp_path,
        "desc.summary",
        p,
        s,
        {"variables": [{"column": "temp_c", "scale": "interval"}]},
    )
    assert table(env, "summary")[0]["cv"] is None


def test_missing_and_nonfinite_are_excluded_and_counted(tmp_path: Path) -> None:
    r = summary(tmp_path, [1.0, None, float("nan"), float("inf"), 3.0])
    assert r["n"] == 2 and r["n_missing"] == 1 and r["n_nonfinite"] == 2 and r["mean"] == 2.0


def test_grouped_summary_matches_per_group_and_keeps_null_group(tmp_path: Path) -> None:
    g = ["a", "b", "a", None, "b", "a"]
    x = [1.0, 10.0, 3.0, 7.0, 20.0, 5.0]
    p, s = write_table(tmp_path / "g.parquet", {"g": (S, g), "x": (F, x)}, units={"x": "kg"})
    env = run(tmp_path, "desc.summary", p, s, {"variables": [{"column": "x"}], "group_by": ["g"]})
    rows = {r["g"]: r for r in table(env, "summary")}
    assert set(rows) == {"a", "b", None}
    assert rows["a"]["mean"] == 3.0 and rows["a"]["n"] == 3 and rows["b"]["mean"] == 15.0
    assert rows[None]["n"] == 1
    assert env.result.estimates == []  # per-group values live in the table


def test_estimates_carry_units_and_intervals(tmp_path: Path) -> None:
    p, s = write_table(tmp_path / "e.parquet", {"x": (F, [1.0, 2.0, 3.0, 4.0])}, units={"x": "kg"})
    env = run(tmp_path, "desc.summary", p, s, {"variables": [{"column": "x"}]})
    mean = next(e for e in env.result.estimates if e.name == "mean(x)")
    assert mean.unit == "kg" and mean.ci_level == 0.95 and mean.ci_method == "Student t"
    assert mean.ci_low is not None and mean.ci_low < 2.5 < (mean.ci_high or 0)
    assert env.method.id == "desc.summary" and env.population.exact
    assert env.inputs[0].artifact_digest == "sha256:test"
    assert "lib:scipy" in env.provenance.environment


@pytest.mark.parametrize(
    ("columns", "cfg", "code"),
    [
        ({"x": (F, [1.0]), "w": (F, [-1.0])}, {"weight": "w"}, "invalid_weight"),
        ({"x": (F, [1.0]), "w": (F, [1.5])}, {"weight": "w"}, "invalid_weight"),
        ({"x": (S, ["a"])}, {}, "invalid_variable"),
    ],
)
def test_invalid_inputs_are_rejected(
    tmp_path: Path,
    columns: dict[str, tuple[LogicalType, list[object]]],
    cfg: dict[str, object],
    code: str,
) -> None:
    p, s = write_table(tmp_path / "bad.parquet", columns)
    with pytest.raises(EngineError) as exc:
        run(tmp_path, "desc.summary", p, s, {"variables": [{"column": "x"}], **cfg})
    assert exc.value.code == code


def test_ordinal_declared_variable_is_refused_for_means(tmp_path: Path) -> None:
    p, s = write_table(tmp_path / "o.parquet", {"rating": (INT, [1, 2, 5])})
    with pytest.raises(EngineError, match="ordinal"):
        run(
            tmp_path,
            "desc.summary",
            p,
            s,
            {"variables": [{"column": "rating", "scale": "ordinal"}]},
        )


def test_config_validation(tmp_path: Path) -> None:
    p, s = write_table(tmp_path / "v.parquet", {"x": (F, [1.0])})
    for bad in (
        {"variables": []},
        {"variables": [{"column": "x"}], "quantiles": [1.5]},
        {"variables": [{"column": "x"}], "unknown": 1},
        {"variables": [{"column": "x"}, {"column": "x"}]},
    ):
        with pytest.raises(EngineError) as exc:
            run(tmp_path, "desc.summary", p, s, bad)
        assert exc.value.code == "invalid_config"


def test_too_many_groups_refused(tmp_path: Path) -> None:
    n = 600
    p, s = write_table(tmp_path / "many.parquet", {"g": (INT, list(range(n))), "x": (F, [1.0] * n)})
    with pytest.raises(EngineError) as exc:
        run(tmp_path, "desc.summary", p, s, {"variables": [{"column": "x"}], "group_by": ["g"]})
    assert exc.value.code == "too_many_groups"


# --- outliers -------------------------------------------------------------------------
def outliers(tmp_path: Path, x: list[float | None], **cfg: object) -> StatEnvelope:
    p, s = write_table(tmp_path / "o.parquet", {"x": (F, x)})
    return run(tmp_path, "desc.outliers", p, s, {"variable": {"column": "x"}, **cfg})


def test_iqr_fences_hand_calculated(tmp_path: Path) -> None:
    # 1..9 + 30: Q1 (type 7) = 3.25, Q3 = 7.75, IQR 4.5, fences -3.5 / 14.5 → only 30 flagged
    env = outliers(tmp_path, [1, 2, 3, 4, 5, 6, 7, 8, 9, 30, None])
    est = {e.name: e.value for e in env.result.estimates}
    assert est["q1"] == 3.25 and est["q3"] == 7.75
    assert est["lower_threshold"] == -3.5 and est["upper_threshold"] == 14.5
    flagged = table(env, "flagged")
    assert [(f["row_number"], f["value"], f["side"]) for f in flagged] == [(10, 30.0, "above")]
    assert table(env, "counts")[0]["n_flagged"] == 1 and env.result.sample.n_used == 10
    assert "not errors" in env.result.interpretation[0]


def test_zscore_and_modified_z(tmp_path: Path) -> None:
    x = [10.0] * 20 + [10.5, 9.5, 50.0]
    z = outliers(tmp_path, x, rule="zscore")
    assert [f["value"] for f in table(z, "flagged")] == [50.0]
    mz = outliers(tmp_path, x, rule="modified_z")  # MAD = 0 → undefined, not "no outliers"
    assert table(mz, "counts")[0]["n_flagged"] is None
    assert "MAD is 0" in (mz.result.estimates[-1].undefined_reason or "")
    y = [1.0, 2.0, 3.0, 4.0, 100.0]
    mz2 = outliers(tmp_path, y, rule="modified_z")
    med, mad = 3.0, 1.0
    score = 0.6745 * (100 - med) / mad
    assert math.isclose(table(mz2, "flagged")[0]["score"], score, rel_tol=REL)
