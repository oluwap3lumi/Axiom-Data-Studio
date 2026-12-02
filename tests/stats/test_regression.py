"""P3.4 correlation and regression — independent validation.

References:
* NIST StRD linear least squares (certified coefficients, SEs, residual SD, R²). OpenBLAS
  selects CPU-specific kernels at run time, so the last ~1–1.5 significant digits differ
  between machines (e.g. Pontius residual SD: LRE 14.6 locally, 13.3 Windows CI, 13.1 Linux
  CI). Thresholds are set at least one digit below the lowest value observed.
* R 4.x on `mtcars`:
  - lm(mpg ~ wt): (Intercept) 37.2851 (SE 1.8776), wt −5.3445 (SE 0.5591); R² 0.7528,
    adjusted 0.7446, residual SE 3.046 on 30 df, F = 91.38 on 1 and 30 df.
  - glm(am ~ wt, binomial): (Intercept) 12.040 (SE 4.510, z 2.670, p 0.00759), wt −4.024
    (SE 1.436, z −2.801, p 0.00509); residual deviance 19.176, null deviance 43.230, AIC 23.176.
  - cor.test(mpg, wt): r = −0.8676594, t = −9.559, df 30, p = 1.294e−10, 95% CI
    [−0.9338264, −0.7440872].
"""

from __future__ import annotations

import math
import re
from pathlib import Path
from typing import Any

import numpy as np
import pytest
from scipy import stats as sps

from axiom_engine.contracts.schema import LogicalType
from axiom_engine.errors import EngineError
from axiom_engine.stats.numeric import lre
from tests.stats.helpers import NIST, run, table, write_table

F, S, INT, B = LogicalType.FLOAT, LogicalType.STRING, LogicalType.INTEGER, LogicalType.BOOLEAN
MPG = [
    21.0,
    21.0,
    22.8,
    21.4,
    18.7,
    18.1,
    14.3,
    24.4,
    22.8,
    19.2,
    17.8,
    16.4,
    17.3,
    15.2,
    10.4,
    10.4,
    14.7,
    32.4,
    30.4,
    33.9,
    21.5,
    15.5,
    15.2,
    13.3,
    19.2,
    27.3,
    26.0,
    30.4,
    15.8,
    19.7,
    15.0,
    21.4,
]
WT = [
    2.620,
    2.875,
    2.320,
    3.215,
    3.440,
    3.460,
    3.570,
    3.190,
    3.150,
    3.440,
    3.440,
    4.070,
    3.730,
    3.780,
    5.250,
    5.424,
    5.345,
    2.200,
    1.615,
    1.835,
    2.465,
    3.520,
    3.435,
    3.840,
    3.845,
    1.935,
    2.140,
    1.513,
    3.170,
    2.770,
    3.570,
    2.780,
]
AM = [
    1,
    1,
    1,
    0,
    0,
    0,
    0,
    0,
    0,
    0,
    0,
    0,
    0,
    0,
    0,
    0,
    0,
    1,
    1,
    1,
    0,
    0,
    0,
    0,
    0,
    1,
    1,
    1,
    1,
    1,
    1,
    1,
]


def _close(a: Any, b: float, digits: int) -> bool:
    assert a is not None
    return math.isclose(float(a), b, rel_tol=0.5 * 10 ** (1 - digits))


def mtcars(tmp_path: Path) -> tuple[Path, Any]:
    return write_table(
        tmp_path / "mtcars.parquet",
        {"mpg": (F, MPG), "wt": (F, WT), "am": (INT, AM)},
        units={"mpg": "mi/gal"},
    )


def coefs(env: Any) -> dict[str, dict[str, Any]]:
    return {r["term"]: r for r in table(env, "coefficients")}


def fit(env: Any) -> dict[str, Any]:
    return {r["statistic"]: r["value"] for r in table(env, "fit")}


# --- NIST linear least squares ----------------------------------------------------------
# name: (predictors, degree, intercept, min LRE coefficients, SEs, residual SD, R²)
NIST_LLS = {
    "Norris": (1, 1, True, 11.0, 12.0, 12.0, 14.0),
    "Pontius": (1, 2, True, 12.0, 12.0, 12.0, 14.0),
    "NoInt1": (1, 1, False, 13.0, 13.5, 13.5, 14.0),
    "NoInt2": (1, 1, False, 13.5, 13.0, 13.5, 14.0),
    "Filip": (1, 10, True, 11.5, 9.0, 13.0, 14.0),
    "Longley": (6, 1, True, 11.0, 11.5, 12.5, 14.0),
    "Wampler1": (1, 5, True, 8.0, 8.5, 8.5, 14.0),  # exact fit: certified SEs and RSD are 0
    "Wampler4": (1, 5, True, 8.0, 12.5, 13.0, 14.0),
}


@pytest.mark.parametrize("name", sorted(NIST_LLS))
def test_nist_linear_least_squares(tmp_path: Path, name: str) -> None:
    k, degree, intercept, min_b, min_se, min_rsd, min_r2 = NIST_LLS[name]
    lines = (NIST / f"lls_{name}.dat").read_text(encoding="latin-1").splitlines()
    header = "\n".join(lines[:12])
    dm = re.search(r"Data\s+\(lines\s+(\d+)\s+to\s+(\d+)\)", header)
    cm = re.search(r"Certified Values\s+\(lines\s+(\d+)\s+to\s+(\d+)\)", header)
    assert dm and cm
    rows = [
        [float(v) for v in ln.split()]
        for ln in lines[int(dm.group(1)) - 1 : int(dm.group(2))]
        if ln.strip()
    ]
    cert = "\n".join(lines[int(cm.group(1)) - 1 : int(cm.group(2))])
    params = [
        (float(m.group(2)), float(m.group(3))) for m in re.finditer(r"B(\d+)\s+(\S+)\s+(\S+)", cert)
    ]
    rsd_m = re.search(r"Standard Deviation\s+(\S+)", cert)
    r2_m = re.search(r"R-Squared\s+(\S+)", cert)
    assert rsd_m and r2_m
    cols: dict[str, Any] = {"y": (F, [r[0] for r in rows])}
    for j in range(k):
        cols[f"x{j + 1}"] = (F, [r[j + 1] for r in rows])
    p, s = write_table(tmp_path / "lls.parquet", cols)
    env = run(
        tmp_path,
        "reg.linear",
        p,
        s,
        {
            "outcome": {"column": "y"},
            "predictors": [{"column": f"x{j + 1}", "degree": degree} for j in range(k)],
            "intercept": intercept,
        },
    )
    est = table(env, "coefficients")
    assert len(est) == len(params)
    assert min(lre(r["estimate"], c) for r, (c, _) in zip(est, params, strict=True)) >= min_b
    assert min(lre(r["se"], c) for r, (_, c) in zip(est, params, strict=True)) >= min_se
    f = fit(env)
    assert lre(f["residual standard error"], float(rsd_m.group(1))) >= min_rsd
    r2_key = next(key for key in f if key.startswith("R²"))
    assert lre(f[r2_key], float(r2_m.group(1))) >= min_r2
    assert ("uncentred" in r2_key) == (not intercept)


# --- linear regression ------------------------------------------------------------------
def test_ols_matches_r_mtcars(tmp_path: Path) -> None:
    p, s = mtcars(tmp_path)
    env = run(
        tmp_path,
        "reg.linear",
        p,
        s,
        {"outcome": {"column": "mpg"}, "predictors": [{"column": "wt"}]},
    )
    c, f = coefs(env), fit(env)
    assert _close(c["(Intercept)"]["estimate"], 37.2851, 6) and _close(
        c["(Intercept)"]["se"], 1.8776, 5
    )
    assert _close(c["wt"]["estimate"], -5.3445, 5) and _close(c["wt"]["se"], 0.5591, 4)
    assert _close(f["R²"], 0.7528, 4) and _close(f["adjusted R²"], 0.7446, 4)
    assert _close(f["residual standard error"], 3.046, 4)
    t = env.result.tests[0]
    assert _close(t.statistic, 91.38, 4) and (t.df, t.df2) == (1, 30)
    assert "not causal" in " ".join(env.result.interpretation)


def test_categorical_dummy_coding_equals_group_means(tmp_path: Path) -> None:
    g = ["a", "a", "b", "b", "b", "c", "c"]
    y = [1.0, 3.0, 10.0, 12.0, 14.0, 5.0, 7.0]
    p, s = write_table(tmp_path / "g.parquet", {"y": (F, y), "g": (S, g)})
    env = run(
        tmp_path,
        "reg.linear",
        p,
        s,
        {"outcome": {"column": "y"}, "predictors": [{"column": "g", "reference": "c"}]},
    )
    c = coefs(env)
    assert set(c) == {"(Intercept)", "g[a]", "g[b]"}
    assert c["(Intercept)"]["estimate"] == pytest.approx(6.0)  # mean of reference c
    assert c["g[a]"]["estimate"] == pytest.approx(2.0 - 6.0)
    assert c["g[b]"]["estimate"] == pytest.approx(12.0 - 6.0)
    assert env.result.charts["levels"] == {"g": {"reference": "c", "levels": ["a", "b"]}}


def test_hc3_matches_statsmodels(tmp_path: Path) -> None:
    import statsmodels.api as sm

    rng = np.random.default_rng(3)
    x = rng.uniform(0, 10, 200)
    y = 2 + 0.5 * x + rng.normal(0, 0.2 + 0.3 * x)  # heteroscedastic
    p, s = write_table(tmp_path / "h.parquet", {"y": (F, y.tolist()), "x": (F, x.tolist())})
    env = run(
        tmp_path,
        "reg.linear",
        p,
        s,
        {"outcome": {"column": "y"}, "predictors": [{"column": "x"}], "robust": "HC3"},
    )
    ref = sm.OLS(y, sm.add_constant(x)).fit(cov_type="HC3")
    c = coefs(env)
    assert c["x"]["se"] == pytest.approx(ref.bse[1], rel=1e-8)
    assert c["(Intercept)"]["se"] == pytest.approx(ref.bse[0], rel=1e-8)
    classic = run(
        tmp_path, "reg.linear", p, s, {"outcome": {"column": "y"}, "predictors": [{"column": "x"}]}
    )
    bp = next(
        ch for ch in classic.result.assumption_checks if ch.assumption_id == "homoscedasticity"
    )
    assert bp.finding == "evidence_against" and "HC3" in bp.note


def test_rank_deficient_design_is_refused(tmp_path: Path) -> None:
    x = [1.0, 2.0, 3.0, 4.0, 5.0]
    p, s = write_table(
        tmp_path / "r.parquet",
        {"y": (F, [2.0, 4.1, 5.9, 8.2, 9.9]), "x1": (F, x), "x2": (F, [2 * v for v in x])},
    )
    with pytest.raises(EngineError) as exc:
        run(
            tmp_path,
            "reg.linear",
            p,
            s,
            {"outcome": {"column": "y"}, "predictors": [{"column": "x1"}, {"column": "x2"}]},
        )
    assert exc.value.code == "rank_deficient" and "x2" in exc.value.message


def test_collinearity_and_influence_diagnostics(tmp_path: Path) -> None:
    rng = np.random.default_rng(11)
    x1 = rng.normal(0, 1, 60)
    x2 = x1 + rng.normal(0, 0.05, 60)
    y = 1 + x1 + rng.normal(0, 0.5, 60)
    y[17] += 15  # gross outlier at row 18
    p, s = write_table(
        tmp_path / "c.parquet",
        {"y": (F, y.tolist()), "x1": (F, x1.tolist()), "x2": (F, x2.tolist())},
    )
    env = run(
        tmp_path,
        "reg.linear",
        p,
        s,
        {"outcome": {"column": "y"}, "predictors": [{"column": "x1"}, {"column": "x2"}]},
    )
    vif = next(
        ch for ch in env.result.assumption_checks if ch.assumption_id == "no_multicollinearity"
    )
    assert vif.finding == "evidence_against" and (vif.statistic or 0) > 10
    infl = table(env, "influence")
    assert infl[0]["row_number"] == 18
    assert env.status.value == "assumption_warning"


def test_listwise_exclusions_are_counted(tmp_path: Path) -> None:
    p, s = write_table(
        tmp_path / "m.parquet",
        {
            "y": (F, [1.0, 2.0, None, 4.0, 5.0, 6.1]),
            "x": (F, [1.0, 2.0, 3.0, float("nan"), 5.0, 6.0]),
        },
    )
    env = run(
        tmp_path, "reg.linear", p, s, {"outcome": {"column": "y"}, "predictors": [{"column": "x"}]}
    )
    assert env.result.sample.n_used == 4
    assert sum(e.count for e in env.result.sample.exclusions) == 2


# --- logistic regression ----------------------------------------------------------------
def test_logistic_matches_r_mtcars(tmp_path: Path) -> None:
    p, s = mtcars(tmp_path)
    env = run(tmp_path, "reg.logistic", p, s, {"outcome": "am", "predictors": [{"column": "wt"}]})
    c, f = coefs(env), fit(env)
    assert _close(c["(Intercept)"]["estimate"], 12.040, 5) and _close(
        c["(Intercept)"]["se"], 4.510, 4
    )
    assert _close(c["wt"]["estimate"], -4.024, 4) and _close(c["wt"]["se"], 1.436, 4)
    assert _close(c["wt"]["z"], -2.801, 4) and _close(c["wt"]["p"], 0.00509, 3)
    assert _close(-2 * f["log-likelihood"], 19.176, 5) and _close(
        -2 * f["null log-likelihood"], 43.230, 5
    )
    assert _close(f["AIC"], 23.176, 5)
    orow = table(env, "odds_ratios")[0]
    assert orow["odds_ratio"] == pytest.approx(math.exp(c["wt"]["estimate"]))
    # definitional check: score equations X'(y − p̂) = 0 at the MLE
    b0, b1 = c["(Intercept)"]["estimate"], c["wt"]["estimate"]
    prob = 1 / (1 + np.exp(-(b0 + b1 * np.array(WT))))
    resid = np.array(AM) - prob
    assert abs(resid.sum()) < 1e-6 and abs((resid * np.array(WT)).sum()) < 1e-6
    epv = next(
        ch for ch in env.result.assumption_checks if ch.assumption_id == "events_per_variable"
    )
    assert epv.finding == "no_evidence_against"  # 13 events / 1 term


def test_logistic_separation_is_refused(tmp_path: Path) -> None:
    p, s = write_table(
        tmp_path / "s.parquet",
        {"y": (B, [False] * 5 + [True] * 5), "x": (F, [float(i) for i in range(10)])},
    )
    with pytest.raises(EngineError) as exc:
        run(tmp_path, "reg.logistic", p, s, {"outcome": "y", "predictors": [{"column": "x"}]})
    assert exc.value.code == "separation"


def test_logistic_event_value_and_errors(tmp_path: Path) -> None:
    status = [
        "won",
        "lost",
        "won",
        "lost",
        "won",
        "won",
        "lost",
        "lost",
        "won",
        "lost",
        "won",
        "lost",
    ]
    x = [1.0, 2.0, 2.5, 1.5, 3.0, 2.0, 1.0, 2.8, 3.5, 0.5, 1.2, 2.2]
    p, s = write_table(tmp_path / "e.parquet", {"status": (S, status), "x": (F, x)})
    with pytest.raises(EngineError) as exc:
        run(tmp_path, "reg.logistic", p, s, {"outcome": "status", "predictors": [{"column": "x"}]})
    assert exc.value.code == "invalid_config"
    env = run(
        tmp_path,
        "reg.logistic",
        p,
        s,
        {"outcome": "status", "event": "won", "predictors": [{"column": "x"}]},
    )
    assert "status = 'won' (6 of 12 rows)" in env.result.interpretation[0]
    with pytest.raises(EngineError) as exc:
        run(
            tmp_path,
            "reg.logistic",
            p,
            s,
            {"outcome": "status", "event": "draw", "predictors": [{"column": "x"}]},
        )
    assert exc.value.code == "unknown_level"


# --- correlation -------------------------------------------------------------------------
def test_pearson_matches_r_cor_test(tmp_path: Path) -> None:
    p, s = mtcars(tmp_path)
    env = run(
        tmp_path,
        "corr.matrix",
        p,
        s,
        {"variables": [{"column": "mpg"}, {"column": "wt"}], "p_adjust": "none"},
    )
    pair = table(env, "pairs")[0]
    assert _close(pair["r"], -0.8676594, 7) and pair["n"] == 32
    assert _close(pair["ci_low"], -0.9338264, 7) and _close(pair["ci_high"], -0.7440872, 7)
    assert _close(pair["p"], 1.294e-10, 4)
    assert "Correlation is not causation." in env.result.interpretation


def test_rank_correlations_and_holm_across_pairs(tmp_path: Path) -> None:
    p, s = mtcars(tmp_path)
    env = run(
        tmp_path,
        "corr.matrix",
        p,
        s,
        {
            "variables": [{"column": "mpg"}, {"column": "wt"}, {"column": "am"}],
            "method": "spearman",
        },
    )
    rows = {(r["variable_1"], r["variable_2"]): r for r in table(env, "pairs")}
    ref = sps.spearmanr(MPG, WT)
    assert rows[("mpg", "wt")]["ρ"] == pytest.approx(ref.statistic, rel=1e-12)
    raw = [r["p"] for r in rows.values()]
    order = np.argsort(raw)
    holm = np.maximum.accumulate([min(1.0, (3 - i) * raw[j]) for i, j in enumerate(order)])
    expected = np.empty(3)
    expected[order] = holm
    assert [r["p_adjusted"] for r in rows.values()] == pytest.approx(list(expected))
    kendall = run(
        tmp_path,
        "corr.matrix",
        p,
        s,
        {"variables": [{"column": "mpg"}, {"column": "wt"}], "method": "kendall"},
    )
    assert table(kendall, "pairs")[0]["τ_b"] == pytest.approx(
        sps.kendalltau(MPG, WT).statistic, rel=1e-12
    )


def test_pairwise_vs_listwise_and_constant_variable(tmp_path: Path) -> None:
    p, s = write_table(
        tmp_path / "pw.parquet",
        {
            "a": (F, [1.0, 2.0, 3.0, 4.0, None]),
            "b": (F, [2.0, 4.0, 5.0, None, 9.0]),
            "c": (F, [1.0, 1.0, 1.0, 1.0, 1.0]),
        },
    )
    pw = run(
        tmp_path,
        "corr.matrix",
        p,
        s,
        {"variables": [{"column": "a"}, {"column": "b"}, {"column": "c"}]},
    )
    rows = {(r["variable_1"], r["variable_2"]): r for r in table(pw, "pairs")}
    assert rows[("a", "b")]["n"] == 3 and rows[("a", "c")]["n"] == 4
    assert rows[("a", "c")]["r"] is None and rows[("a", "c")]["note"] == "a variable is constant"
    lw = run(
        tmp_path,
        "corr.matrix",
        p,
        s,
        {"variables": [{"column": "a"}, {"column": "b"}], "missing": "listwise"},
    )
    assert table(lw, "pairs")[0]["n"] == 3 and lw.result.sample.exclusions


def test_closed_form_vif_matches_statsmodels(tmp_path: Path) -> None:
    import statsmodels.api as sm
    from statsmodels.stats.outliers_influence import variance_inflation_factor

    rng = np.random.default_rng(5)
    a = rng.normal(size=300)
    b = 0.7 * a + rng.normal(scale=0.5, size=300)
    c = rng.normal(size=300)
    g = np.where(rng.random(300) < 0.4, "u", "v")
    y = a + b + c + rng.normal(size=300)
    p, s = write_table(
        tmp_path / "v.parquet",
        {
            "y": (F, y.tolist()),
            "a": (F, a.tolist()),
            "b": (F, b.tolist()),
            "c": (F, c.tolist()),
            "g": (S, g.tolist()),
        },
    )
    env = run(
        tmp_path,
        "reg.linear",
        p,
        s,
        {
            "outcome": {"column": "y"},
            "predictors": [{"column": "a"}, {"column": "b"}, {"column": "c"}, {"column": "g"}],
        },
    )
    got = {r["term"]: r["VIF"] for r in table(env, "vif")}
    design = sm.add_constant(np.column_stack([a, b, c, (g == "v").astype(float)]))
    ref = {
        t: variance_inflation_factor(design, i + 1) for i, t in enumerate(["a", "b", "c", "g[v]"])
    }
    assert got == pytest.approx(ref, rel=1e-9)
