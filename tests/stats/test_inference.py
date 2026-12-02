"""P3.3 hypothesis tests — independent validation.

References (values as printed by R 4.x; compared at the printed precision):
* Student's sleep data (R `sleep`): paired t = −4.0621, df 9, p = 0.002833, CI [−2.4598858,
  −0.7001142]; Welch t = −1.8608, df = 17.776, p = 0.07939, CI [−3.3654832, 0.2054832];
  wilcox.test W = 25.5, p = 0.06933; paired signed-rank V = 0.
* PlantGrowth (R `PlantGrowth`): aov F(2, 27) = 4.846, p = 0.01591; TukeyHSD trt2−trt1
  0.865 (p 0.0120064), trt1−ctrl −0.371 (p 0.3908711), trt2−ctrl 0.494 (p 0.1979960);
  kruskal.test χ² = 7.9882, df 2, p = 0.01842.
* Agresti (2007) party identification by gender: χ² = 30.07, df 2, p = 2.954e−07.
* Fisher's tea tasting: p = 0.4857, conditional MLE odds ratio 6.408309 (R's uniroot
  tolerance limits it to ~6 digits). The interval is verified against its definition with
  SciPy's Fisher noncentral hypergeometric distribution instead of R's printout, because R
  finds the bounds with a coarse root-finder tolerance.
* p.adjust(c(.01,.02,.03,.04,.05)): holm .05 .08 .09 .09 .09; BH all .05; bonferroni .05 .1
  .15 .2 .25.
* G*Power 3.1: two-sample t d = 0.5, α .05, power .8 → 64 per group; one-sample → 34; one-way
  ANOVA f = 0.25, k = 4 → total 180 (balanced: 45 per group).
* NIST StRD ANOVA certified values (LRE thresholds below).
"""

from __future__ import annotations

import math
import re
from pathlib import Path
from typing import Any

import numpy as np
import pytest
from scipy import stats as sps
from statsmodels.stats.weightstats import CompareMeans, DescrStatsW, ttest_ind

from axiom_engine.contracts.schema import LogicalType
from axiom_engine.contracts.stats import StatEnvelope
from axiom_engine.errors import EngineError
from axiom_engine.stats.numeric import lre
from axiom_engine.stats.power import PowerRequest, power_analysis
from tests.stats.helpers import NIST, run, table, write_table

F, S, INT = LogicalType.FLOAT, LogicalType.STRING, LogicalType.INTEGER
SLEEP1 = [0.7, -1.6, -0.2, -1.2, -0.1, 3.4, 3.7, 0.8, 0.0, 2.0]
SLEEP2 = [1.9, 0.8, 1.1, 0.1, -0.1, 4.4, 5.5, 1.6, 4.6, 3.4]
PLANT = {
    "ctrl": [4.17, 5.58, 5.18, 6.11, 4.50, 4.61, 5.17, 4.53, 5.33, 5.14],
    "trt1": [4.81, 4.17, 4.41, 3.59, 5.87, 3.83, 6.03, 4.89, 4.32, 4.69],
    "trt2": [6.31, 5.12, 5.54, 5.50, 5.37, 5.29, 4.92, 6.15, 5.80, 5.26],
}


def _close(a: float | None, b: float, digits: int) -> bool:
    """Equal at R's printed precision (``digits`` significant digits)."""
    assert a is not None
    return math.isclose(a, b, rel_tol=0.5 * 10 ** (1 - digits))


def sleep_wide(tmp_path: Path) -> tuple[Path, Any]:
    return write_table(tmp_path / "sleep_w.parquet", {"drug1": (F, SLEEP1), "drug2": (F, SLEEP2)})


def sleep_long(tmp_path: Path) -> tuple[Path, Any]:
    return write_table(
        tmp_path / "sleep_l.parquet",
        {"extra": (F, SLEEP1 + SLEEP2), "group": (S, ["1"] * 10 + ["2"] * 10)},
        units={"extra": "hours"},
    )


def plant(tmp_path: Path) -> tuple[Path, Any]:
    g = [k for k, v in PLANT.items() for _ in v]
    y = [x for v in PLANT.values() for x in v]
    return write_table(tmp_path / "plant.parquet", {"weight": (F, y), "group": (S, g)})


# --- t-tests ----------------------------------------------------------------------------
def test_paired_t_matches_r_sleep(tmp_path: Path) -> None:
    p, s = sleep_wide(tmp_path)
    env = run(
        tmp_path,
        "test.t_paired",
        p,
        s,
        {"first": {"column": "drug1"}, "second": {"column": "drug2"}},
    )
    t = env.result.tests[0]
    assert _close(t.statistic, -4.0621, 5) and t.df == 9 and _close(t.p_value, 0.002833, 4)
    diff = env.result.estimates[0]
    assert math.isclose(diff.value or 0, -1.58, rel_tol=1e-12)
    assert _close(diff.ci_low, -2.4598858, 8) and _close(diff.ci_high, -0.7001142, 7)
    d = env.result.effect_sizes[0]
    diffs = np.array(SLEEP1) - np.array(SLEEP2)
    assert math.isclose(d.value or 0, diffs.mean() / diffs.std(ddof=1), rel_tol=1e-12)
    # noncentral-t interval: the bounds invert the noncentral t CDF at the observed t
    n = 10
    assert d.ci_low is not None and d.ci_high is not None
    assert math.isclose(sps.nct.cdf(t.statistic, 9, d.ci_low * math.sqrt(n)), 0.975, abs_tol=1e-8)
    assert math.isclose(sps.nct.cdf(t.statistic, 9, d.ci_high * math.sqrt(n)), 0.025, abs_tol=1e-8)
    assert env.result.effect_sizes[1].name == "Hedges' g"


def test_welch_t_matches_r_sleep_and_statsmodels(tmp_path: Path) -> None:
    p, s = sleep_long(tmp_path)
    env = run(
        tmp_path,
        "test.t_independent",
        p,
        s,
        {"outcome": {"column": "extra"}, "group_column": "group", "groups": ["1", "2"]},
    )
    t = env.result.tests[0]
    assert t.name == "Welch's t"
    assert (
        _close(t.statistic, -1.8608, 5)
        and _close(t.df, 17.776, 5)
        and _close(t.p_value, 0.07939, 4)
    )
    diff = env.result.estimates[0]
    assert diff.unit == "hours"
    assert _close(diff.ci_low, -3.3654832, 8) and _close(diff.ci_high, 0.2054832, 7)
    # independent implementation (statsmodels) agrees to 1e-10
    sm_t, _, sm_df = ttest_ind(SLEEP1, SLEEP2, usevar="unequal")
    assert math.isclose(t.statistic or 0, sm_t, rel_tol=1e-10) and math.isclose(
        t.df or 0, sm_df, rel_tol=1e-10
    )
    lo, hi = CompareMeans(DescrStatsW(SLEEP1), DescrStatsW(SLEEP2)).tconfint_diff(usevar="unequal")
    assert math.isclose(diff.ci_low or 0, lo, rel_tol=1e-10) and math.isclose(
        diff.ci_high or 0, hi, rel_tol=1e-10
    )
    # Student's t
    st = run(
        tmp_path,
        "test.t_independent",
        p,
        s,
        {"outcome": {"column": "extra"}, "group_column": "group", "equal_variances": True},
    )
    sm_t2, sm_p2, _ = ttest_ind(SLEEP1, SLEEP2, usevar="pooled")
    assert (
        math.isclose(st.result.tests[0].statistic or 0, sm_t2, rel_tol=1e-10)
        and st.result.tests[0].df == 18
    )
    assert math.isclose(st.result.tests[0].p_value or 0, sm_p2, rel_tol=1e-10)


def test_one_sample_t_hand_formula_and_one_sided(tmp_path: Path) -> None:
    x = [5.1, 4.9, 5.6, 5.8, 6.0, 5.2]
    p, s = write_table(tmp_path / "o.parquet", {"x": (F, x)})
    env = run(
        tmp_path,
        "test.t_one_sample",
        p,
        s,
        {"variable": {"column": "x"}, "mu0": 5, "alternative": "greater"},
    )
    a = np.array(x)
    tval = (a.mean() - 5) / (a.std(ddof=1) / math.sqrt(6))
    test = env.result.tests[0]
    assert math.isclose(test.statistic or 0, tval, rel_tol=1e-12)
    assert math.isclose(test.p_value or 0, sps.t.sf(tval, 5), rel_tol=1e-10)
    est = env.result.estimates[0]
    lower = a.mean() - 5 - sps.t.ppf(0.95, 5) * a.std(ddof=1) / math.sqrt(6)
    assert math.isclose(est.ci_low or 0, lower, rel_tol=1e-10) and est.ci_high is None  # +∞
    assert env.result.hypotheses is not None and env.result.hypotheses.tail == "greater"


def test_non_significance_is_not_evidence_of_no_effect(tmp_path: Path) -> None:
    p, s = sleep_long(tmp_path)
    env = run(
        tmp_path,
        "test.t_independent",
        p,
        s,
        {"outcome": {"column": "extra"}, "group_column": "group"},
    )
    text = env.result.interpretation[0]
    assert "not evidence that H0 is true" in text and "proves" not in text


def test_undefined_t_for_constant_data(tmp_path: Path) -> None:
    p, s = write_table(tmp_path / "c.parquet", {"x": (F, [3.0, 3.0, 3.0])})
    env = run(tmp_path, "test.t_one_sample", p, s, {"variable": {"column": "x"}, "mu0": 1})
    t = env.result.tests[0]
    assert (
        t.statistic is None and t.p_value is None and "zero variance" in (t.undefined_reason or "")
    )


def test_normality_check_flags_skewed_data_and_sets_status(tmp_path: Path) -> None:
    x = np.random.default_rng(1).exponential(1.0, 300).tolist()
    p, s = write_table(tmp_path / "e.parquet", {"x": (F, x)})
    env = run(tmp_path, "test.t_one_sample", p, s, {"variable": {"column": "x"}, "mu0": 1})
    check = env.result.assumption_checks[0]
    assert check.method.startswith("Shapiro") and check.finding == "evidence_against"
    assert env.status.value == "assumption_warning"


# --- rank tests ---------------------------------------------------------------------------
def test_mann_whitney_matches_r_sleep(tmp_path: Path) -> None:
    p, s = sleep_long(tmp_path)
    env = run(
        tmp_path,
        "test.mann_whitney",
        p,
        s,
        {"outcome": {"column": "extra"}, "group_column": "group", "groups": ["1", "2"]},
    )
    t = env.result.tests[0]
    assert t.statistic == 25.5 and _close(t.p_value, 0.06933, 4) and t.exact is False
    ps = env.result.effect_sizes[0]
    assert ps.value == 25.5 / 100 and env.result.effect_sizes[1].value == pytest.approx(
        2 * 0.255 - 1
    )


def test_wilcoxon_signed_rank_sleep(tmp_path: Path) -> None:
    p, s = sleep_wide(tmp_path)
    env = run(
        tmp_path,
        "test.wilcoxon",
        p,
        s,
        {"first": {"column": "drug1"}, "second": {"column": "drug2"}},
    )
    t = env.result.tests[0]
    d = np.array(SLEEP1) - np.array(SLEEP2)
    ref = sps.wilcoxon(d, zero_method="wilcox")
    assert t.statistic == 0.0 and math.isclose(t.p_value or 0, ref.pvalue, rel_tol=1e-12)
    assert env.result.effect_sizes[0].value == -1.0  # all non-zero differences negative
    assert "1 zero difference(s) were dropped" in env.result.interpretation[1]


# --- ANOVA family -----------------------------------------------------------------------------
def test_anova_and_tukey_match_r_plantgrowth(tmp_path: Path) -> None:
    p, s = plant(tmp_path)
    env = run(
        tmp_path,
        "test.anova_oneway",
        p,
        s,
        {"outcome": {"column": "weight"}, "group_column": "group"},
    )
    t = env.result.tests[0]
    assert (
        (t.df, t.df2) == (2, 27) and _close(t.statistic, 4.846, 4) and _close(t.p_value, 0.01591, 4)
    )
    ref = sps.f_oneway(*PLANT.values())
    assert math.isclose(t.statistic or 0, ref.statistic, rel_tol=1e-12)
    post = {(r["group_1"], r["group_2"]): r for r in table(env, "post_hoc")}
    assert _close(post[("trt1", "trt2")]["p_adjusted"], 0.0120064, 6)
    assert _close(post[("ctrl", "trt1")]["p_adjusted"], 0.3908711, 7)
    assert _close(post[("ctrl", "trt2")]["p_adjusted"], 0.1979960, 6)
    assert post[("trt1", "trt2")]["mean_difference"] == pytest.approx(-0.865)
    eta = next(e for e in env.result.effect_sizes if e.name == "η²")
    an = {r["source"]: r for r in table(env, "anova")}
    assert eta.value == pytest.approx(an["between groups"]["sum_sq"] / an["total"]["sum_sq"])


def test_welch_anova_and_holm_post_hoc(tmp_path: Path) -> None:
    from statsmodels.stats.oneway import anova_oneway

    p, s = plant(tmp_path)
    env = run(
        tmp_path,
        "test.anova_oneway",
        p,
        s,
        {
            "outcome": {"column": "weight"},
            "group_column": "group",
            "welch": True,
            "post_hoc": "pairwise_welch_holm",
        },
    )
    w = anova_oneway(list(PLANT.values()), use_var="unequal")
    t = env.result.tests[0]
    assert t.name == "Welch F" and math.isclose(t.statistic or 0, w.statistic, rel_tol=1e-12)
    rows = table(env, "post_hoc")
    raw = [r["p_unadjusted"] for r in rows]
    m = len(raw)
    order = np.argsort(raw)
    holm = np.maximum.accumulate([min(1.0, (m - i) * raw[j]) for i, j in enumerate(order)])
    expected = np.empty(m)
    expected[order] = holm
    assert [r["p_adjusted"] for r in rows] == pytest.approx(list(expected))


def test_kruskal_matches_r_plantgrowth(tmp_path: Path) -> None:
    p, s = plant(tmp_path)
    env = run(
        tmp_path, "test.kruskal", p, s, {"outcome": {"column": "weight"}, "group_column": "group"}
    )
    t = env.result.tests[0]
    assert _close(t.statistic, 7.9882, 5) and t.df == 2 and _close(t.p_value, 0.01842, 4)
    assert env.result.effect_sizes[0].value == pytest.approx((t.statistic or 0) / 29)


NIST_ANOVA_MIN_LRE = {
    # At least one digit below the lowest value observed (last digits vary by CPU/BLAS).
    "anova_SmLs01": 14.0,
    "anova_SmLs03": 14.0,
    "anova_SiRstv": 12.0,
    "anova_SmLs04": 9.0,
    "anova_AtmWtAg": 9.0,
    # 13-significant-digit inputs (1000000000000.4): float64 spacing at 1e12 is 1.2e-4, so
    # the inputs themselves carry only ~4 correct digits of the within-group variation.
    "anova_SmLs07": 3.0,
}


@pytest.mark.parametrize("name", sorted(NIST_ANOVA_MIN_LRE))
def test_nist_anova_certified_values(tmp_path: Path, name: str) -> None:
    lines = (NIST / f"{name}.dat").read_text(encoding="latin-1").splitlines()
    m = re.search(r"Data\s+\(lines\s+(\d+)\s+to\s+(\d+)\)", "\n".join(lines[:15]))
    assert m
    a, b = int(m.group(1)), int(m.group(2))
    rows = [ln.split() for ln in lines[a - 1 : b] if ln.strip()]
    cert = "\n".join(lines[35:50])
    bt = re.search(r"Between \S+\s+(\d+)\s+(\S+)\s+(\S+)\s+(\S+)", cert)
    wt = re.search(r"Within \S+\s+(\d+)\s+(\S+)\s+(\S+)", cert)
    assert bt and wt
    p, s = write_table(
        tmp_path / "n.parquet",
        {"g": (S, [r[0] for r in rows]), "y": (F, [float(r[1]) for r in rows])},
    )
    env = run(
        tmp_path,
        "test.anova_oneway",
        p,
        s,
        {"outcome": {"column": "y"}, "group_column": "g", "post_hoc": "none"},
    )
    an = {r["source"]: r for r in table(env, "anova")}
    t = env.result.tests[0]
    minimum = NIST_ANOVA_MIN_LRE[name]
    assert t.df == int(bt.group(1)) and t.df2 == int(wt.group(1))
    assert lre(t.statistic or 0, float(bt.group(4))) >= minimum
    assert lre(an["between groups"]["sum_sq"], float(bt.group(2))) >= minimum
    assert lre(an["within groups"]["sum_sq"], float(wt.group(2))) >= minimum


# --- contingency ---------------------------------------------------------------------------
def _expand(counts: dict[tuple[str, str], int]) -> tuple[list[str], list[str]]:
    r: list[str] = []
    c: list[str] = []
    for (a, b), n in counts.items():
        r += [a] * n
        c += [b] * n
    return r, c


def test_chi_square_matches_r_agresti(tmp_path: Path) -> None:
    counts = {
        ("F", "Dem"): 762,
        ("F", "Ind"): 327,
        ("F", "Rep"): 468,
        ("M", "Dem"): 484,
        ("M", "Ind"): 239,
        ("M", "Rep"): 477,
    }
    r, c = _expand(counts)
    p, s = write_table(tmp_path / "x.parquet", {"gender": (S, r), "party": (S, c)})
    env = run(
        tmp_path,
        "test.chi_square",
        p,
        s,
        {"rows": {"column": "gender"}, "columns": {"column": "party"}},
    )
    t = env.result.tests[0]
    assert _close(t.statistic, 30.07, 4) and t.df == 2 and _close(t.p_value, 2.954e-07, 4)
    v = env.result.effect_sizes[0]
    assert v.value == pytest.approx(math.sqrt((t.statistic or 0) / 2757))
    assert env.result.assumption_checks[0].finding == "no_evidence_against"
    obs = table(env, "observed")
    assert obs[-1]["Total"] == 2757
    res = {row["gender"]: row for row in table(env, "adjusted_residuals")}
    assert res["F"]["Dem"] > 2 and res["M"]["Dem"] < -2  # Agresti Table 2.5: 4.50 / −4.50
    assert _close(res["F"]["Dem"], 4.50, 3)


def test_chi_square_sparse_table_warns(tmp_path: Path) -> None:
    r, c = _expand({("a", "x"): 3, ("a", "y"): 1, ("b", "x"): 1, ("b", "y"): 3})
    p, s = write_table(tmp_path / "s.parquet", {"r": (S, r), "c": (S, c)})
    env = run(
        tmp_path, "test.chi_square", p, s, {"rows": {"column": "r"}, "columns": {"column": "c"}}
    )
    assert env.result.assumption_checks[0].finding == "evidence_against"
    assert (
        "Fisher" in env.result.assumption_checks[0].note
        and env.status.value == "assumption_warning"
    )


def test_fisher_matches_r_tea_tasting(tmp_path: Path) -> None:
    r, c = _expand({("milk", "milk"): 3, ("milk", "tea"): 1, ("tea", "milk"): 1, ("tea", "tea"): 3})
    p, s = write_table(tmp_path / "t.parquet", {"poured": (S, r), "guess": (S, c)})
    env = run(
        tmp_path,
        "test.fisher_exact",
        p,
        s,
        {"rows": {"column": "poured"}, "columns": {"column": "guess"}},
    )
    assert _close(env.result.tests[0].p_value, 0.4857, 4) and env.result.tests[0].exact
    orr = env.result.estimates[0]
    assert _close(orr.value, 6.408309, 6)
    # Definitions (conditional on margins: X = top-left cell ~ Fisher noncentral
    # hypergeometric(M=8, n=4, N=4, odds)): the MLE makes E[X] equal the observed 3; the
    # 95% bounds put 2.5% in the upper tail (lower bound) and lower tail (upper bound).
    nch = sps.nchypergeom_fisher
    assert orr.value and orr.ci_low and orr.ci_high
    assert math.isclose(nch.mean(8, 4, 4, orr.value), 3.0, rel_tol=1e-6)
    assert math.isclose(nch.sf(2, 8, 4, 4, orr.ci_low), 0.025, rel_tol=1e-4)
    assert math.isclose(nch.cdf(3, 8, 4, 4, orr.ci_high), 0.025, rel_tol=1e-4)


def test_fisher_requires_2x2(tmp_path: Path) -> None:
    p, s = write_table(
        tmp_path / "f.parquet", {"r": (S, ["a", "b", "c"]), "c": (S, ["x", "y", "x"])}
    )
    with pytest.raises(EngineError) as exc:
        run(
            tmp_path,
            "test.fisher_exact",
            p,
            s,
            {"rows": {"column": "r"}, "columns": {"column": "c"}},
        )
    assert exc.value.code == "not_2x2"


# --- resampling and multiplicity ---------------------------------------------------------------
def test_bootstrap_is_seeded_and_reproducible(tmp_path: Path) -> None:
    x = np.random.default_rng(5).normal(10, 2, 80).tolist()
    p, s = write_table(tmp_path / "b.parquet", {"x": (F, x)})
    cfg = {"variable": {"column": "x"}, "n_resamples": 2000, "seed": 7}
    e1 = run(tmp_path, "test.bootstrap_ci", p, s, cfg).result.estimates[0]
    e2 = run(tmp_path, "test.bootstrap_ci", p, s, cfg).result.estimates[0]
    e3 = run(tmp_path, "test.bootstrap_ci", p, s, dict(cfg, seed=8)).result.estimates[0]
    assert (e1.ci_low, e1.ci_high) == (e2.ci_low, e2.ci_high) != (e3.ci_low, e3.ci_high)
    assert e1.value == pytest.approx(float(np.mean(x)))
    # BCa interval for normal data is close to the t interval (sanity, not identity)
    se = float(np.std(x, ddof=1)) / math.sqrt(80)
    assert abs((e1.ci_high or 0) - (e1.ci_low or 0) - 2 * 1.99 * se) < 0.2 * 2 * 1.99 * se
    env = run(tmp_path, "test.bootstrap_ci", p, s, cfg)
    assert env.provenance.seed == 7 and env.parameters["seed"] == 7


def test_bootstrap_two_group_difference(tmp_path: Path) -> None:
    p, s = sleep_long(tmp_path)
    env = run(
        tmp_path,
        "test.bootstrap_ci",
        p,
        s,
        {
            "variable": {"column": "extra"},
            "group_column": "group",
            "groups": ["2", "1"],
            "statistic": "median",
            "n_resamples": 2000,
            "method": "percentile",
        },
    )
    est = env.result.estimates[0]
    assert est.value == pytest.approx(float(np.median(SLEEP2) - np.median(SLEEP1)))
    assert est.ci_low is not None and est.ci_low < (est.value or 0) < (est.ci_high or 0)


def test_permutation_exact_enumeration(tmp_path: Path) -> None:
    p, s = write_table(
        tmp_path / "p.parquet",
        {"y": (F, [1.0, 2.0, 3.0, 4.0, 5.0, 6.0]), "g": (S, ["a"] * 3 + ["b"] * 3)},
    )
    env = run(
        tmp_path,
        "test.permutation",
        p,
        s,
        {"outcome": {"column": "y"}, "group_column": "g", "n_resamples": 999},
    )
    t = env.result.tests[0]
    # 20 equally likely splits; observed −3 and its mirror +3 are the 2 most extreme
    assert t.exact and t.statistic == -3.0 and t.p_value == pytest.approx(2 / 20)


def test_resampling_work_is_bounded(tmp_path: Path) -> None:
    from axiom_engine.stats import resampling

    p, s = write_table(tmp_path / "w.parquet", {"x": (F, [1.0, 2.0, 3.0])})
    old = resampling.MAX_WORK
    resampling.MAX_WORK = 100
    try:
        with pytest.raises(EngineError) as exc:
            run(
                tmp_path,
                "test.bootstrap_ci",
                p,
                s,
                {"variable": {"column": "x"}, "n_resamples": 1000},
            )
        assert exc.value.code == "resampling_too_large"
    finally:
        resampling.MAX_WORK = old


@pytest.mark.parametrize(
    ("method", "expected"),
    [
        ("holm", [0.05, 0.08, 0.09, 0.09, 0.09]),
        ("fdr_bh", [0.05] * 5),
        ("bonferroni", [0.05, 0.1, 0.15, 0.2, 0.25]),
    ],
)
def test_p_adjust_matches_r(tmp_path: Path, method: str, expected: list[float]) -> None:
    p, s = write_table(
        tmp_path / "pa.parquet",
        {"p": (F, [0.01, 0.02, 0.03, 0.04, 0.05]), "test": (S, list("abcde"))},
    )
    env = run(
        tmp_path, "test.p_adjust", p, s, {"p_column": "p", "label_column": "test", "method": method}
    )
    rows = table(env, "adjusted")
    assert [r["p_adjusted"] for r in rows] == pytest.approx(expected)
    assert [r["test"] for r in rows] == list("abcde")


def test_p_adjust_rejects_invalid_p(tmp_path: Path) -> None:
    p, s = write_table(tmp_path / "bad.parquet", {"p": (F, [0.2, 1.5])})
    with pytest.raises(EngineError) as exc:
        run(tmp_path, "test.p_adjust", p, s, {"p_column": "p"})
    assert exc.value.code == "invalid_p_values"


# --- power -------------------------------------------------------------------------------
@pytest.mark.parametrize(
    ("req", "n_required", "n_total"),
    [
        ({"test": "t_two_sample", "solve_for": "n", "effect_size": 0.5, "power": 0.8}, 64, 128),
        ({"test": "t_one_sample", "solve_for": "n", "effect_size": 0.5, "power": 0.8}, 34, 34),
        (
            {
                "test": "anova_oneway",
                "solve_for": "n",
                "effect_size": 0.25,
                "power": 0.8,
                "k_groups": 4,
            },
            179,  # statsmodels total (178.x) rounded up; G*Power reports the balanced 180
            180,
        ),
    ],
)
def test_power_matches_gpower(req: dict[str, Any], n_required: int, n_total: int) -> None:
    res = power_analysis(PowerRequest.model_validate(req))
    assert res.n_required == n_required and res.n_total == n_total
    assert res.curve and all(0 < c.power < 1 for c in res.curve)


def test_power_round_trip_and_validation() -> None:
    res = power_analysis(
        PowerRequest(test="t_two_sample", solve_for="power", effect_size=0.5, n=64)
    )
    assert res.value == pytest.approx(0.8015, abs=1e-3)
    es = power_analysis(PowerRequest(test="t_two_sample", solve_for="effect_size", n=64, power=0.8))
    assert es.value == pytest.approx(0.4991, abs=1e-3)
    prop = power_analysis(
        PowerRequest(test="two_proportions", solve_for="n", p1=0.6, p2=0.5, power=0.8)
    )
    assert prop.effect_size == pytest.approx(
        2 * math.asin(math.sqrt(0.6)) - 2 * math.asin(math.sqrt(0.5))
    )
    for bad in (
        {"test": "t_two_sample", "solve_for": "n", "effect_size": 0.5, "power": 0.8, "n": 20},
        {"test": "anova_oneway", "solve_for": "n", "effect_size": 0.25, "power": 0.8},
        {"test": "two_proportions", "solve_for": "n", "p1": 0.5, "power": 0.8},
    ):
        with pytest.raises(ValueError):
            PowerRequest.model_validate(bad)


# --- design / input errors ------------------------------------------------------------------
@pytest.mark.parametrize(
    ("method", "cfg", "code"),
    [
        (
            "test.t_independent",
            {"outcome": {"column": "weight"}, "group_column": "group"},
            "wrong_group_count",
        ),
        (
            "test.t_independent",
            {"outcome": {"column": "weight"}, "group_column": "group", "groups": ["ctrl", "nope"]},
            "unknown_group",
        ),
        (
            "test.t_independent",
            {
                "outcome": {"column": "weight", "scale": "ordinal"},
                "group_column": "group",
                "groups": ["ctrl", "trt1"],
            },
            "invalid_variable",
        ),
        (
            "test.chi_square",
            {"rows": {"column": "weight"}, "columns": {"column": "group"}},
            "invalid_variable",
        ),
    ],
)
def test_design_errors(tmp_path: Path, method: str, cfg: dict[str, Any], code: str) -> None:
    p, s = plant(tmp_path)
    with pytest.raises(EngineError) as exc:
        run(tmp_path, method, p, s, cfg)
    assert exc.value.code == code


def test_ordinal_outcome_allowed_for_rank_test(tmp_path: Path) -> None:
    p, s = write_table(
        tmp_path / "r.parquet",
        {"rating": (INT, [1, 2, 2, 3, 4, 5, 5, 4]), "g": (S, ["a"] * 4 + ["b"] * 4)},
    )
    env: StatEnvelope = run(
        tmp_path,
        "test.mann_whitney",
        p,
        s,
        {"outcome": {"column": "rating", "scale": "ordinal"}, "group_column": "g"},
    )
    assert env.result.tests[0].statistic is not None


def test_bca_jackknife_cost_is_bounded(tmp_path: Path) -> None:
    """n = 2000, 999 resamples: resampling work 2.0e6 is within a 3e6 bound, but BCa's
    jackknife (n² = 4e6) is not — BCa is refused with advice; percentile still runs."""
    from axiom_engine.stats import resampling

    x = np.random.default_rng(2).normal(size=2000).tolist()
    p, s = write_table(tmp_path / "j.parquet", {"x": (F, x)})
    old = resampling.MAX_WORK
    resampling.MAX_WORK = 3_000_000
    try:
        with pytest.raises(EngineError) as exc:
            run(
                tmp_path,
                "test.bootstrap_ci",
                p,
                s,
                {"variable": {"column": "x"}, "n_resamples": 999},
            )
        assert exc.value.code == "resampling_too_large" and "percentile" in exc.value.message
        env = run(
            tmp_path,
            "test.bootstrap_ci",
            p,
            s,
            {"variable": {"column": "x"}, "n_resamples": 999, "method": "percentile"},
        )
        assert env.result.estimates[0].ci_low is not None
    finally:
        resampling.MAX_WORK = old


def test_paired_mismatch_uses_complete_pairs_only(tmp_path: Path) -> None:
    """Incomplete pairs (one measurement missing) are excluded and counted, never imputed."""
    p, s = write_table(
        tmp_path / "pm.parquet",
        {
            "before": (F, [1.0, 2.0, None, 4.0, 5.0, 6.0]),
            "after": (F, [1.5, 2.5, 3.5, float("nan"), 5.9, 6.4]),
        },
    )
    env = run(
        tmp_path,
        "test.t_paired",
        p,
        s,
        {"first": {"column": "before"}, "second": {"column": "after"}},
    )
    assert env.result.sample.n_used == 4 and env.result.tests[0].df == 3
    reasons = {e.reason: e.count for e in env.result.sample.exclusions}
    assert reasons == {"'before' is NULL": 1, "'after' is NaN/±inf": 1}
    d = np.array([1.0, 2.0, 5.0, 6.0]) - np.array([1.5, 2.5, 5.9, 6.4])
    assert env.result.estimates[0].value == pytest.approx(d.mean())
