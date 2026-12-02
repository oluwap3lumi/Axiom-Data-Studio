"""Inferential tests for location differences: t-tests (one-sample, paired, independent
Student/Welch), Mann–Whitney U, Wilcoxon signed-rank, one-way ANOVA (classic/Welch, with
post-hoc) and Kruskal–Wallis.

Rules (AGENTS.md): explicit design (paired vs independent), alternative, alpha and missing
policy; every test returns statistic, df (where applicable), p-value, an effect size with
its definition, an interval where supported, and assumption diagnostics. Assumption checks
report evidence, they never "confirm" an assumption. Non-significance is never presented as
evidence of no effect. All computations call SciPy/statsmodels; Axiom code orchestrates.
"""

from __future__ import annotations

import math
from typing import Any, Literal

import numpy as np
from pydantic import Field, JsonValue, model_validator

from axiom_engine.contracts.envelope import Notice
from axiom_engine.contracts.schema import DatasetSchema, LogicalType
from axiom_engine.contracts.stats import (
    Assumption,
    AssumptionCheck,
    EffectSize,
    Estimate,
    Exclusion,
    Hypotheses,
    MeasurementScale,
    Reference,
    ResultTable,
    SampleAccounting,
    StatisticalResult,
    TestStatistic,
    VariableRef,
    VariableRole,
)
from axiom_engine.errors import EngineError
from axiom_engine.execution.context import ExecutionContext
from axiom_engine.stats.core import (
    Frame,
    FrameMethod,
    StrictConfig,
    as_json_scalar,
    column_schema,
    finite_or_none,
    require_numeric,
    scale_of,
)

Alternative = Literal["two-sided", "less", "greater"]
NUMERIC_SCALES = (MeasurementScale.INTERVAL, MeasurementScale.RATIO)
ORDERED_SCALES = (MeasurementScale.ORDINAL, *NUMERIC_SCALES)
GROUP_TYPES = frozenset(
    {LogicalType.STRING, LogicalType.INTEGER, LogicalType.BOOLEAN, LogicalType.DATE}
)
MAX_GROUPS = 50
SHAPIRO_MAX = 5000
QQ_POINTS = 400
TAIL_TEXT = {"two-sided": "≠", "less": "<", "greater": ">"}
SCIPY = Reference(
    citation="Virtanen, P. et al. (2020). SciPy 1.0: fundamental algorithms for scientific "
    "computing in Python. Nature Methods 17, 261–272.",
    url="https://doi.org/10.1038/s41592-019-0686-2",
)
CUMMING = Reference(
    citation="Cumming, G. & Finch, S. (2001). A primer on the understanding, use, and "
    "calculation of confidence intervals that are based on central and noncentral "
    "distributions. Educational and Psychological Measurement 61(4), 532–574.",
    url="https://doi.org/10.1177/0013164401614002",
)
INDEPENDENCE = Assumption(
    id="independence",
    statement="Observations are independent (within and between groups, or between pairs). "
    "This follows from the study design and cannot be tested from the data.",
    assessable=False,
)


# --- shared configuration and helpers --------------------------------------------------
class TestConfig(StrictConfig):
    alternative: Alternative = "two-sided"
    alpha: float = Field(0.05, gt=0, lt=0.5)
    ci_level: float = Field(0.95, gt=0.5, lt=1)


class TwoGroupConfig(TestConfig):
    outcome: VariableRef
    group_column: str
    groups: list[JsonValue] | None = Field(
        None,
        min_length=2,
        max_length=2,
        description="The two group values [first, second]; required unless the column has "
        "exactly two non-null values",
    )


def _group_label(v: Any) -> Any:
    return as_json_scalar(v)


def _check_group_column(schema: DatasetSchema, name: str) -> None:
    col = column_schema(schema, name)
    if col.logical_type not in GROUP_TYPES:
        raise EngineError(
            "invalid_variable",
            f"'{name}' ({col.logical_type.value}) cannot define groups; use a categorical "
            "column or bin it first.",
            {"column": name},
        )


def _require_outcome(
    schema: DatasetSchema, ref: VariableRef, scales: tuple[MeasurementScale, ...]
) -> None:
    col = require_numeric(schema, ref.column)
    scale = scale_of(col, ref.scale)
    if scale not in scales:
        allowed = ", ".join(s.value for s in scales)
        raise EngineError(
            "invalid_variable",
            f"'{ref.column}' is declared {scale.value}; this test needs {allowed} data.",
            {"column": ref.column},
        )


def _missing(frame: Frame, names: list[str]) -> tuple[Any, list[Exclusion]]:
    """Complete-case mask over ``names`` and the exclusions it implies."""
    ok = np.ones(frame.n_rows, dtype=bool)
    excl = []
    for n in names:
        c = frame[n]
        if int(np.sum(c.null)):
            excl.append(Exclusion(reason=f"'{n}' is NULL", count=int(np.sum(c.null & ok))))
        if int(np.sum(c.nonfinite)):
            excl.append(Exclusion(reason=f"'{n}' is NaN/±inf", count=int(np.sum(c.nonfinite & ok))))
        ok &= c.valid
    return ok, [e for e in excl if e.count]


def _groups(
    frame: Frame, outcome: str, group_column: str, wanted: list[Any] | None, k: int | None
) -> tuple[list[Any], list[Any], list[Exclusion], int]:
    """Valid outcome values per group (labels, arrays), exclusions, rows used."""
    ok, excl = _missing(frame, [outcome, group_column])
    y = frame[outcome].values
    keyed = np.empty(frame.n_rows, dtype=object)
    keyed[:] = [_group_label(v) for v in frame[group_column].values]
    labels_all = sorted(set(keyed[ok]), key=lambda v: (str(type(v)), str(v)))
    if wanted is not None:
        missing = [w for w in wanted if w not in labels_all]
        if missing:
            raise EngineError(
                "unknown_group",
                f"Group value(s) {missing} not found in '{group_column}' (after excluding "
                "missing outcomes).",
                {"column": group_column},
            )
        labels = list(wanted)
        member = np.array([v in labels for v in keyed], dtype=bool)
        other = int(np.sum(ok & ~member))
        if other:
            excl.append(Exclusion(reason="row belongs to another group", count=other))
    else:
        labels = labels_all
    if k is not None and len(labels) != k:
        raise EngineError(
            "wrong_group_count",
            f"'{group_column}' has {len(labels)} groups; this test compares exactly {k}. "
            "Choose the groups explicitly.",
            {"column": group_column},
        )
    if len(labels) > MAX_GROUPS:
        raise EngineError("too_many_groups", f"More than {MAX_GROUPS} groups.")
    arrays = [y[ok & (keyed == lab)] for lab in labels]
    used = int(sum(len(a) for a in arrays))
    return labels, arrays, excl, used


def _normality(x: Any, label: str, alpha: float = 0.05) -> AssumptionCheck:
    from scipy import stats  # noqa: PLC0415

    n = len(x)
    if n < 3:
        return AssumptionCheck(
            assumption_id="normality",
            method=f"Shapiro–Wilk ({label})",
            finding="not_assessed",
            note=f"n = {n}: too few observations to assess normality.",
        )
    if n > SHAPIRO_MAX:
        return AssumptionCheck(
            assumption_id="normality",
            method=f"Shapiro–Wilk ({label})",
            finding="not_assessed",
            note=f"n = {n} > {SHAPIRO_MAX}: not computed. With large samples the t procedure "
            "relies on the approximate normality of the mean; inspect the Q–Q plot for "
            "extreme skew or outliers.",
        )
    if float(np.ptp(x)) == 0:
        return AssumptionCheck(
            assumption_id="normality",
            method=f"Shapiro–Wilk ({label})",
            finding="not_assessed",
            note="All values are equal.",
        )
    r = stats.shapiro(x)
    p = float(r.pvalue)
    return AssumptionCheck(
        assumption_id="normality",
        method=f"Shapiro–Wilk ({label})",
        statistic=float(r.statistic),
        p_value=p,
        finding="evidence_against" if p < alpha else "no_evidence_against",
        note=(
            f"p = {p:.3g} < {alpha}: evidence of non-normality. Consider a rank-based test or "
            "a bootstrap interval, especially for small samples."
            if p < alpha
            else f"p = {p:.3g}: no evidence against normality (this does not show the data "
            "are normal; small samples have little power to detect non-normality)."
        ),
    )


def _qq(x: Any) -> dict[str, Any]:
    from scipy import stats  # noqa: PLC0415

    if len(x) < 3:
        return {}
    xs = np.sort(x)
    if len(xs) > QQ_POINTS:
        xs = xs[np.linspace(0, len(xs) - 1, QQ_POINTS).astype(int)]
    probs = (np.arange(1, len(xs) + 1) - 0.5) / len(xs)
    return {
        "theoretical": [float(v) for v in stats.norm.ppf(probs)],
        "sample": [float(v) for v in xs],
    }


def _p_text(p: float | None, alpha: float, h0: str) -> str:
    if p is None:
        return "The p-value is undefined (see the test's undefined reason)."
    if p < alpha:
        return (
            f"p = {p:.3g} < α = {alpha}: the data provide evidence against H0 ({h0}). "
            "Statistical significance does not measure the size or importance of an effect."
        )
    return (
        f"p = {p:.3g} ≥ α = {alpha}: the data do not provide sufficient evidence against H0 "
        f"({h0}). This is not evidence that H0 is true; see the interval for the range of "
        "effects compatible with the data."
    )


def _undefined_test(name: str, reason: str) -> TestStatistic:
    return TestStatistic(name=name, statistic=None, undefined_reason=reason)


def _hedges_j(df: float) -> float:
    from scipy.special import gammaln  # noqa: PLC0415

    return float(math.exp(gammaln(df / 2) - gammaln((df - 1) / 2)) / math.sqrt(df / 2))


def _ncp_interval(t: float, df: float, level: float) -> tuple[float, float] | None:
    """Confidence interval for the noncentrality parameter by inverting the noncentral t
    CDF (Cumming & Finch 2001). Returns None if the root finder cannot bracket."""
    from scipy import optimize, stats  # noqa: PLC0415

    a = (1 - level) / 2

    def solve(target: float, direction: int) -> float:
        # The CDF decreases in ncp. Start at the observed t and step outwards only until the
        # sign changes: the far tails of nct.cdf are numerically unstable (NaN).
        def f(ncp: float) -> float:
            v = float(stats.nct.cdf(t, df, ncp))
            if not math.isfinite(v):
                raise ValueError("non-finite noncentral t CDF")
            return v - target

        x0, f0, step = t, f(t), 0.5
        for _ in range(60):
            x1 = x0 + direction * step
            f1 = f(x1)
            if f0 * f1 <= 0:
                lo, hi = sorted((x0, x1))
                return float(optimize.brentq(f, lo, hi, xtol=1e-12, maxiter=500))
            x0, f0, step = x1, f1, step * 2
        raise ValueError("no bracket")

    try:
        return solve(1 - a, -1), solve(a, +1)
    except (ValueError, RuntimeError):
        return None


def _d_effect(
    d: float | None,
    t: float | None,
    df: float,
    *,
    scale: float,
    level: float,
    definition: str,
    name: str,
) -> list[EffectSize]:
    """Cohen's d with noncentral-t interval, plus Hedges' g (small-sample corrected)."""
    if d is None or t is None or not math.isfinite(d):
        return [
            EffectSize(
                name=name, value=None, definition=definition, undefined_reason="zero variance"
            )
        ]
    ci = _ncp_interval(t, df, level)
    lo, hi = (ci[0] / scale, ci[1] / scale) if ci else (None, None)
    j = _hedges_j(df) if df > 1 else None
    out = [
        EffectSize(
            name=name,
            value=d,
            ci_low=lo,
            ci_high=hi,
            ci_level=level if ci else None,
            ci_method="noncentral t inversion" if ci else None,
            definition=definition,
        )
    ]
    if j is not None:
        out.append(
            EffectSize(
                name="Hedges' g",
                value=d * j,
                ci_low=lo * j if lo is not None else None,
                ci_high=hi * j if hi is not None else None,
                ci_level=level if ci else None,
                ci_method="noncentral t inversion × J" if ci else None,
                definition=f"{name} × J(df), exact small-sample bias correction J = "
                "Γ(df/2) / (√(df/2) Γ((df−1)/2))",
            )
        )
    return out


def _mean_ci(
    diff: float, se: float, df: float, level: float, alternative: Alternative
) -> tuple[float | None, float | None]:
    from scipy import stats  # noqa: PLC0415

    if not math.isfinite(se) or se == 0:
        return None, None
    if alternative == "two-sided":
        q = float(stats.t.ppf(1 - (1 - level) / 2, df))
        return diff - q * se, diff + q * se
    q = float(stats.t.ppf(level, df))
    return (diff - q * se, math.inf) if alternative == "greater" else (-math.inf, diff + q * se)


def _ci_note(alternative: Alternative) -> str:
    return (
        "two-sided interval"
        if alternative == "two-sided"
        else "one-sided interval matching the alternative (the open bound is ±∞, shown as null)"
    )


# --- one-sample and paired t ------------------------------------------------------------
class OneSampleConfig(TestConfig):
    variable: VariableRef
    mu0: float = Field(0.0, description="Hypothesised population mean")


class PairedConfig(TestConfig):
    first: VariableRef
    second: VariableRef
    mu0: float = Field(0.0, description="Hypothesised mean of (first − second)")

    @model_validator(mode="after")
    def _distinct(self) -> PairedConfig:
        if self.first.column == self.second.column:
            raise ValueError("first and second must be different columns")
        return self


def _t_on_sample(
    x: Any,
    mu0: float,
    config: TestConfig,
    *,
    label: str,
    unit: str | None,
    d_name: str,
    d_def: str,
) -> tuple[list[TestStatistic], list[Estimate], list[EffectSize], str | None]:
    from scipy import stats  # noqa: PLC0415

    n = len(x)
    if n < 2:
        reason = f"n = {n}: at least 2 observations are needed"
        return [_undefined_test("t", reason)], [], [], reason
    mean = float(np.mean(x))
    sd = float(np.std(x, ddof=1))
    se = sd / math.sqrt(n)
    if sd == 0:
        reason = "zero variance: the t statistic is undefined"
        return (
            [_undefined_test("t", reason)],
            [
                Estimate(
                    name=f"mean({label}) − μ0", value=mean - mu0, unit=unit, undefined_reason=None
                )
            ],
            [],
            reason,
        )
    r = stats.ttest_1samp(x, mu0, alternative=config.alternative)
    t, p = float(r.statistic), float(r.pvalue)
    lo, hi = _mean_ci(mean - mu0, se, n - 1, config.ci_level, config.alternative)
    d = (mean - mu0) / sd
    return (
        [TestStatistic(name="t", statistic=t, df=float(n - 1), p_value=p, exact=True)],
        [
            Estimate(
                name=f"mean({label}) − μ0",
                value=mean - mu0,
                se=se,
                ci_low=finite_or_none(lo),
                ci_high=finite_or_none(hi),
                ci_level=config.ci_level,
                ci_method=f"Student t, {_ci_note(config.alternative)}",
                unit=unit,
            ),
            Estimate(name=f"mean({label})", value=mean, unit=unit),
            Estimate(name=f"sd({label})", value=sd, unit=unit),
        ],
        _d_effect(
            d, t, n - 1, scale=math.sqrt(n), level=config.ci_level, definition=d_def, name=d_name
        ),
        None,
    )


class OneSampleTMethod(FrameMethod):
    id = "test.t_one_sample"
    family = "inferential"
    title = "One-sample t-test"
    purpose = "Tests whether a population mean differs from a hypothesised value μ0."
    roles = (
        VariableRole(name="variable", description="Numeric outcome", scales=list(NUMERIC_SCALES)),
    )
    config_model = OneSampleConfig
    assumptions = (
        INDEPENDENCE,
        Assumption(
            id="normality",
            statement="The sample mean is approximately normally distributed (data roughly "
            "normal, or n large without extreme skew/outliers).",
            assessable=True,
            diagnostic="Shapiro–Wilk (n ≤ 5000) and a Q–Q plot",
        ),
    )
    sample_requirements = "n ≥ 2 with non-zero variance."
    missing_policy = "NULL and non-finite values are excluded and counted."
    computation = "Exact; scipy.stats.ttest_1samp."
    outputs = (
        "t, df, p, mean difference with CI, Cohen's d and Hedges' g with CI, normality check",
    )
    interpretation_rules = ("Non-significance does not show the mean equals μ0.",)
    limitations = ("Sensitive to outliers; consider the Wilcoxon signed-rank test or a bootstrap.",)
    references = (SCIPY, CUMMING)

    def validate(self, schema: DatasetSchema, config: OneSampleConfig) -> list[Notice]:
        _require_outcome(schema, config.variable, NUMERIC_SCALES)
        return []

    def columns(self, config: OneSampleConfig) -> list[str]:
        return [config.variable.column]

    def compute(
        self, frame: Frame, config: OneSampleConfig, ctx: ExecutionContext
    ) -> StatisticalResult:
        name = config.variable.column
        ok, excl = _missing(frame, [name])
        x = frame[name].values[ok]
        unit = frame[name].schema.unit
        h0 = f"mean({name}) = {config.mu0:g}"
        tests, est, eff, _ = _t_on_sample(
            x,
            config.mu0,
            config,
            label=name,
            unit=unit,
            d_name="Cohen's d",
            d_def="(mean − μ0) / SD (sample SD, n − 1)",
        )
        return StatisticalResult(
            analysis_kind=self.id,
            variables={"variable": [name]},
            sample=SampleAccounting(
                n_rows=frame.n_rows,
                n_used=len(x),
                exclusions=excl,
                missing_policy=self.missing_policy,
            ),
            alpha=config.alpha,
            hypotheses=Hypotheses(
                null=h0,
                alternative=f"mean({name}) {TAIL_TEXT[config.alternative]} {config.mu0:g}",
                tail=config.alternative,
            ),
            tests=tests,
            estimates=est,
            effect_sizes=eff,
            assumption_checks=[_normality(x, name)],
            interpretation=[_p_text(tests[0].p_value, config.alpha, h0)],
            charts={"qq": _qq(x)},
        )


class PairedTMethod(FrameMethod):
    id = "test.t_paired"
    family = "inferential"
    title = "Paired t-test"
    purpose = "Tests whether the mean within-pair difference (first − second) differs from μ0."
    roles = (
        VariableRole(
            name="first", description="Measurement 1 (same unit as 2)", scales=list(NUMERIC_SCALES)
        ),
        VariableRole(name="second", description="Measurement 2", scales=list(NUMERIC_SCALES)),
    )
    config_model = PairedConfig
    assumptions = (
        Assumption(
            id="pairing",
            statement="Each row holds two measurements of the same unit (before/after, matched "
            "pair); pairs are independent of each other.",
            assessable=False,
        ),
        Assumption(
            id="normality",
            statement="The mean of the differences is approximately normal.",
            assessable=True,
            diagnostic="Shapiro–Wilk on the differences and a Q–Q plot",
        ),
    )
    sample_requirements = "≥ 2 complete pairs with non-constant differences."
    missing_policy = (
        "Rows where either measurement is NULL/non-finite are excluded (complete pairs only)."
    )
    computation = "Exact; t-test on the differences (scipy.stats.ttest_rel)."
    outputs = ("t, df, p, mean difference with CI, Cohen's d_z and Hedges' g with CI",)
    interpretation_rules = ("The effect size d_z standardises by the SD of the differences.",)
    limitations = (
        "Requires the two columns to share a unit; this is not verified beyond declared units.",
    )
    references = (SCIPY, CUMMING)

    def validate(self, schema: DatasetSchema, config: PairedConfig) -> list[Notice]:
        _require_outcome(schema, config.first, NUMERIC_SCALES)
        _require_outcome(schema, config.second, NUMERIC_SCALES)
        u1 = column_schema(schema, config.first.column).unit
        u2 = column_schema(schema, config.second.column).unit
        if u1 and u2 and u1 != u2:
            raise EngineError(
                "unit_mismatch", f"Paired measurements have different units ({u1} vs {u2})."
            )
        return []

    def columns(self, config: PairedConfig) -> list[str]:
        return [config.first.column, config.second.column]

    def compute(
        self, frame: Frame, config: PairedConfig, ctx: ExecutionContext
    ) -> StatisticalResult:
        a, b = config.first.column, config.second.column
        ok, excl = _missing(frame, [a, b])
        diff = frame[a].values[ok] - frame[b].values[ok]
        unit = frame[a].schema.unit or frame[b].schema.unit
        label = f"{a} − {b}"
        h0 = f"mean({label}) = {config.mu0:g}"
        tests, est, eff, _ = _t_on_sample(
            diff,
            config.mu0,
            config,
            label=label,
            unit=unit,
            d_name="Cohen's d_z",
            d_def="(mean difference − μ0) / SD of differences",
        )
        return StatisticalResult(
            analysis_kind=self.id,
            variables={"first": [a], "second": [b]},
            sample=SampleAccounting(
                n_rows=frame.n_rows,
                n_used=len(diff),
                exclusions=excl,
                missing_policy=self.missing_policy,
            ),
            alpha=config.alpha,
            hypotheses=Hypotheses(
                null=h0,
                alternative=f"mean({label}) {TAIL_TEXT[config.alternative]} {config.mu0:g}",
                tail=config.alternative,
            ),
            tests=tests,
            estimates=est,
            effect_sizes=eff,
            assumption_checks=[_normality(diff, "differences")],
            interpretation=[_p_text(tests[0].p_value, config.alpha, h0)],
            charts={"qq": _qq(diff)},
        )


# --- independent t (Student / Welch) ---------------------------------------------------
class IndependentTConfig(TwoGroupConfig):
    equal_variances: bool = Field(
        False,
        description="False: Welch's t (default, robust to unequal variances); True: Student's t",
    )


def _levene(arrays: list[Any], alpha: float) -> AssumptionCheck:
    from scipy import stats  # noqa: PLC0415

    if any(len(a) < 2 for a in arrays):
        return AssumptionCheck(
            assumption_id="equal_variances",
            method="Brown–Forsythe",
            finding="not_assessed",
            note="A group has fewer than 2 observations.",
        )
    r = stats.levene(*arrays, center="median")
    p = finite_or_none(r.pvalue)
    if p is None:
        return AssumptionCheck(
            assumption_id="equal_variances",
            method="Brown–Forsythe",
            finding="not_assessed",
            note="Undefined (constant groups).",
        )
    return AssumptionCheck(
        assumption_id="equal_variances",
        method="Brown–Forsythe (Levene, median-centred)",
        statistic=float(r.statistic),
        p_value=p,
        finding="evidence_against" if p < alpha else "no_evidence_against",
        note=f"p = {p:.3g}"
        + (
            ": evidence of unequal variances."
            if p < alpha
            else ": no evidence of unequal variances."
        ),
    )


class IndependentTMethod(FrameMethod):
    id = "test.t_independent"
    family = "inferential"
    title = "Independent-samples t-test (Welch / Student)"
    purpose = "Tests whether two independent groups have different population means."
    roles = (
        VariableRole(name="outcome", description="Numeric outcome", scales=list(NUMERIC_SCALES)),
        VariableRole(
            name="group_column",
            description="Column defining the two groups",
            scales=[MeasurementScale.NOMINAL, MeasurementScale.BINARY],
        ),
    )
    config_model = IndependentTConfig
    assumptions = (
        INDEPENDENCE,
        Assumption(
            id="normality",
            statement="Each group's mean is approximately normal.",
            assessable=True,
            diagnostic="Shapiro–Wilk per group",
        ),
        Assumption(
            id="equal_variances",
            statement="Student's t assumes equal variances; Welch's t (default) does not.",
            assessable=True,
            diagnostic="Brown–Forsythe test (informative for Welch)",
        ),
    )
    sample_requirements = "≥ 2 observations per group, not all equal."
    missing_policy = "Rows with a NULL/non-finite outcome or NULL group are excluded and counted."
    computation = "Exact; scipy.stats.ttest_ind (equal_var per configuration)."
    outputs = (
        "t, df (Welch–Satterthwaite for Welch), p, mean difference with CI, Hedges' g with CI, checks",
    )
    interpretation_rules = ("Difference = mean(first group) − mean(second group).",)
    limitations = ("Sensitive to outliers; consider Mann–Whitney or a permutation test.",)
    references = (
        SCIPY,
        CUMMING,
        Reference(
            citation="Welch, B. L. (1947). The generalization of 'Student's' problem when several different population variances are involved. Biometrika 34, 28–35."
        ),
        Reference(
            citation="Delacre, M., Lakens, D. & Leys, C. (2017). Why psychologists should by default use Welch's t-test. International Review of Social Psychology 30(1), 92–101."
        ),
    )

    def validate(self, schema: DatasetSchema, config: IndependentTConfig) -> list[Notice]:
        _require_outcome(schema, config.outcome, NUMERIC_SCALES)
        _check_group_column(schema, config.group_column)
        return []

    def columns(self, config: IndependentTConfig) -> list[str]:
        return [config.outcome.column]

    def native_columns(self, config: IndependentTConfig) -> list[str]:
        return [config.group_column]

    def compute(
        self, frame: Frame, config: IndependentTConfig, ctx: ExecutionContext
    ) -> StatisticalResult:
        from scipy import stats  # noqa: PLC0415

        y = config.outcome.column
        labels, (a, b), excl, used = _groups(frame, y, config.group_column, config.groups, 2)
        unit = frame[y].schema.unit
        la, lb = labels
        h0 = f"mean({y} | {la}) = mean({y} | {lb})"
        name = "Welch's t" if not config.equal_variances else "Student's t"
        tests: list[TestStatistic]
        est: list[Estimate] = []
        eff: list[EffectSize] = []
        n1, n2 = len(a), len(b)
        diff = float(np.mean(a) - np.mean(b)) if n1 and n2 else None
        if n1 < 2 or n2 < 2:
            tests = [_undefined_test(name, "each group needs at least 2 observations")]
        else:
            v1, v2 = float(np.var(a, ddof=1)), float(np.var(b, ddof=1))
            if v1 == 0 and v2 == 0:
                tests = [_undefined_test(name, "zero variance in both groups")]
            else:
                r = stats.ttest_ind(
                    a, b, equal_var=config.equal_variances, alternative=config.alternative
                )
                t, p = float(r.statistic), float(r.pvalue)
                if config.equal_variances:
                    df = float(n1 + n2 - 2)
                    sp2 = ((n1 - 1) * v1 + (n2 - 1) * v2) / df
                    se = math.sqrt(sp2 * (1 / n1 + 1 / n2))
                else:
                    se = math.sqrt(v1 / n1 + v2 / n2)
                    df = (v1 / n1 + v2 / n2) ** 2 / (
                        (v1 / n1) ** 2 / (n1 - 1) + (v2 / n2) ** 2 / (n2 - 1)
                    )
                tests = [TestStatistic(name=name, statistic=t, df=df, p_value=p, exact=True)]
                diff = float(np.mean(a) - np.mean(b))
                lo, hi = _mean_ci(diff, se, df, config.ci_level, config.alternative)
                est.append(
                    Estimate(
                        name=f"mean difference ({la} − {lb})",
                        value=diff,
                        se=se,
                        ci_low=finite_or_none(lo),
                        ci_high=finite_or_none(hi),
                        ci_level=config.ci_level,
                        ci_method=f"{name}, {_ci_note(config.alternative)}",
                        unit=unit,
                    )
                )
                # Standardised by the pooled SD (Hedges' g); CI from the Student-t ncp.
                sp = math.sqrt(((n1 - 1) * v1 + (n2 - 1) * v2) / (n1 + n2 - 2))
                d = diff / sp if sp > 0 else None
                t_pooled = d / math.sqrt(1 / n1 + 1 / n2) if d is not None else None
                eff = _d_effect(
                    d,
                    t_pooled,
                    n1 + n2 - 2,
                    scale=1 / math.sqrt(1 / n1 + 1 / n2),
                    level=config.ci_level,
                    definition="(mean₁ − mean₂) / pooled SD",
                    name="Cohen's d (pooled SD)",
                )
        for lab, arr in ((la, a), (lb, b)):
            est.append(
                Estimate(
                    name=f"mean({lab})",
                    value=float(np.mean(arr)) if len(arr) else None,
                    unit=unit,
                    undefined_reason=None if len(arr) else "empty group",
                )
            )
        checks = [_normality(a, str(la)), _normality(b, str(lb)), _levene([a, b], 0.05)]
        return StatisticalResult(
            analysis_kind=self.id,
            variables={"outcome": [y], "group_column": [config.group_column]},
            sample=SampleAccounting(
                n_rows=frame.n_rows,
                n_used=used,
                exclusions=excl,
                missing_policy=self.missing_policy,
            ),
            alpha=config.alpha,
            hypotheses=Hypotheses(
                null=h0,
                alternative=f"mean({y} | {la}) {TAIL_TEXT[config.alternative]} mean({y} | {lb})",
                tail=config.alternative,
            ),
            tests=tests,
            estimates=est,
            effect_sizes=eff,
            tables=[_group_table(labels, [a, b], unit)],
            assumption_checks=checks,
            interpretation=[_p_text(tests[0].p_value, config.alpha, h0)],
            charts={"groups": _box_data(labels, [a, b])},
        )


def _group_table(labels: list[Any], arrays: list[Any], unit: str | None) -> ResultTable:
    rows = []
    for lab, a in zip(labels, arrays, strict=True):
        n = len(a)
        rows.append(
            [
                lab,
                n,
                float(np.mean(a)) if n else None,
                float(np.std(a, ddof=1)) if n > 1 else None,
                float(np.median(a)) if n else None,
                float(np.min(a)) if n else None,
                float(np.max(a)) if n else None,
            ]
        )
    return ResultTable(
        name="groups",
        columns=["group", "n", "mean", "sd", "median", "min", "max"],
        rows=rows,
        note=f"Unit: {unit}" if unit else None,
    )


def _box_data(labels: list[Any], arrays: list[Any]) -> list[dict[str, Any]]:
    out = []
    for lab, a in zip(labels, arrays, strict=True):
        if len(a) == 0:
            continue
        q1, med, q3 = (float(v) for v in np.quantile(a, [0.25, 0.5, 0.75]))
        out.append(
            {
                "group": str(lab),
                "q1": q1,
                "median": med,
                "q3": q3,
                "min": float(np.min(a)),
                "max": float(np.max(a)),
                "n": len(a),
            }
        )
    return out


# --- Mann–Whitney U ----------------------------------------------------------------------
class MannWhitneyConfig(TwoGroupConfig):
    method: Literal["auto", "exact", "asymptotic"] = "auto"


class MannWhitneyMethod(FrameMethod):
    id = "test.mann_whitney"
    family = "inferential"
    title = "Mann–Whitney U (Wilcoxon rank-sum) test"
    purpose = (
        "Rank-based test of whether values in one independent group tend to be larger than in "
        "the other (stochastic superiority)."
    )
    roles = (
        VariableRole(
            name="outcome", description="Ordinal or numeric outcome", scales=list(ORDERED_SCALES)
        ),
        VariableRole(
            name="group_column",
            description="Column defining the two groups",
            scales=[MeasurementScale.NOMINAL, MeasurementScale.BINARY],
        ),
    )
    config_model = MannWhitneyConfig
    assumptions = (
        INDEPENDENCE,
        Assumption(
            id="interpretation_of_medians",
            statement="The test compares distributions, not medians. It is a test of medians "
            "only if both distributions have the same shape.",
            assessable=False,
        ),
    )
    sample_requirements = "≥ 1 observation per group (meaningful power needs more)."
    missing_policy = "Rows with a missing outcome or group are excluded and counted."
    computation = "scipy.stats.mannwhitneyu; exact null distribution for small samples without ties ('auto'), else normal approximation with tie and continuity correction."
    outputs = ("U (first group), p, probability of superiority and rank-biserial correlation",)
    interpretation_rules = ("Probability of superiority = P(X₁ > X₂) + ½ P(X₁ = X₂).",)
    limitations = ("No confidence interval for the location shift is reported (P3).",)
    references = (
        SCIPY,
        Reference(
            citation="Mann, H. B. & Whitney, D. R. (1947). On a test of whether one of two random variables is stochastically larger than the other. Ann. Math. Statist. 18, 50–60."
        ),
        Reference(
            citation="Kerby, D. S. (2014). The simple difference formula: an approach to teaching nonparametric correlation. Comprehensive Psychology 3."
        ),
    )

    def validate(self, schema: DatasetSchema, config: MannWhitneyConfig) -> list[Notice]:
        _require_outcome(schema, config.outcome, ORDERED_SCALES)
        _check_group_column(schema, config.group_column)
        return []

    def columns(self, config: MannWhitneyConfig) -> list[str]:
        return [config.outcome.column]

    def native_columns(self, config: MannWhitneyConfig) -> list[str]:
        return [config.group_column]

    def compute(
        self, frame: Frame, config: MannWhitneyConfig, ctx: ExecutionContext
    ) -> StatisticalResult:
        from scipy import stats  # noqa: PLC0415

        y = config.outcome.column
        labels, (a, b), excl, used = _groups(frame, y, config.group_column, config.groups, 2)
        la, lb = labels
        h0 = f"P({y}|{la} > {y}|{lb}) = P({y}|{la} < {y}|{lb})"
        eff: list[EffectSize] = []
        if len(a) == 0 or len(b) == 0:
            tests = [_undefined_test("U", "a group is empty")]
        else:
            r = stats.mannwhitneyu(a, b, alternative=config.alternative, method=config.method)
            u1 = float(r.statistic)
            ties = len(np.unique(np.concatenate([a, b]))) < len(a) + len(b)
            exact = config.method == "exact" or (
                config.method == "auto" and not ties and max(len(a), len(b)) <= 8
            )
            tests = [
                TestStatistic(name="U", statistic=u1, p_value=finite_or_none(r.pvalue), exact=exact)
            ]
            ps = u1 / (len(a) * len(b))
            eff = [
                EffectSize(
                    name="probability of superiority",
                    value=ps,
                    definition=f"U₁ / (n₁ n₂) = P({la} > {lb}) + ½ P(tie)",
                ),
                EffectSize(
                    name="rank-biserial r",
                    value=2 * ps - 1,
                    definition="2·PS − 1 (Kerby 2014); ranges −1 to 1",
                ),
            ]
        return StatisticalResult(
            analysis_kind=self.id,
            variables={"outcome": [y], "group_column": [config.group_column]},
            sample=SampleAccounting(
                n_rows=frame.n_rows,
                n_used=used,
                exclusions=excl,
                missing_policy=self.missing_policy,
            ),
            alpha=config.alpha,
            hypotheses=Hypotheses(
                null=h0,
                alternative=f"{la} values tend to be {'different from' if config.alternative == 'two-sided' else ('smaller than' if config.alternative == 'less' else 'larger than')} {lb} values",
                tail=config.alternative,
            ),
            tests=tests,
            effect_sizes=eff,
            tables=[_group_table(labels, [a, b], frame[y].schema.unit)],
            interpretation=[_p_text(tests[0].p_value, config.alpha, h0)],
            charts={"groups": _box_data(labels, [a, b])},
        )


# --- Wilcoxon signed-rank ------------------------------------------------------------------
class WilcoxonConfig(TestConfig):
    first: VariableRef
    second: VariableRef | None = Field(
        None, description="Omit for a one-sample test of first − mu0"
    )
    mu0: float = 0.0
    zero_method: Literal["wilcox", "pratt"] = "wilcox"
    method: Literal["auto", "exact", "approx"] = "auto"


class WilcoxonMethod(FrameMethod):
    id = "test.wilcoxon"
    family = "inferential"
    title = "Wilcoxon signed-rank test"
    purpose = (
        "Rank-based test of whether paired differences (or values − μ0) are symmetric about zero."
    )
    roles = (
        VariableRole(name="first", description="Measurement 1", scales=list(NUMERIC_SCALES)),
        VariableRole(
            name="second",
            description="Measurement 2 (paired), optional",
            scales=list(NUMERIC_SCALES),
            min_count=0,
        ),
    )
    config_model = WilcoxonConfig
    assumptions = (
        Assumption(
            id="pairing", statement="Pairs are independent of each other.", assessable=False
        ),
        Assumption(
            id="symmetry",
            statement="Differences are symmetric about their median (for a location interpretation).",
            assessable=False,
        ),
    )
    sample_requirements = "≥ 1 non-zero difference."
    missing_policy = "Incomplete pairs are excluded; zero differences are dropped ('wilcox') or ranked ('pratt'), as configured."
    computation = "scipy.stats.wilcoxon."
    outputs = ("W (sum of positive ranks), p, matched-pairs rank-biserial correlation",)
    interpretation_rules = ("Rank-biserial r = (T⁺ − T⁻)/(T⁺ + T⁻).",)
    limitations = ()
    references = (
        SCIPY,
        Reference(
            citation="Wilcoxon, F. (1945). Individual comparisons by ranking methods. Biometrics Bulletin 1(6), 80–83."
        ),
    )

    def validate(self, schema: DatasetSchema, config: WilcoxonConfig) -> list[Notice]:
        _require_outcome(schema, config.first, NUMERIC_SCALES)
        if config.second:
            _require_outcome(schema, config.second, NUMERIC_SCALES)
        return []

    def columns(self, config: WilcoxonConfig) -> list[str]:
        return [config.first.column] + ([config.second.column] if config.second else [])

    def compute(
        self, frame: Frame, config: WilcoxonConfig, ctx: ExecutionContext
    ) -> StatisticalResult:
        from scipy import stats  # noqa: PLC0415

        cols = self.columns(config)
        ok, excl = _missing(frame, cols)
        d = (
            frame[cols[0]].values[ok]
            - (frame[cols[1]].values[ok] if len(cols) == 2 else 0)
            - config.mu0
        )
        label = f"{cols[0]} − {cols[1]}" if len(cols) == 2 else f"{cols[0]} − {config.mu0:g}"
        nz = d[d != 0] if config.zero_method == "wilcox" else d
        zeros = int(np.sum(d == 0))
        eff: list[EffectSize] = []
        if np.count_nonzero(d) == 0:
            tests = [_undefined_test("W", "all differences are zero")]
        else:
            r = stats.wilcoxon(
                d,
                zero_method=config.zero_method,
                alternative=config.alternative,
                method=config.method,
            )
            ranks = stats.rankdata(np.abs(nz))
            tp, tm = float(np.sum(ranks[nz > 0])), float(np.sum(ranks[nz < 0]))
            tests = [
                TestStatistic(
                    name="W (T⁺)", statistic=tp, p_value=finite_or_none(r.pvalue), exact=None
                )
            ]
            eff = [
                EffectSize(
                    name="matched-pairs rank-biserial r",
                    value=(tp - tm) / (tp + tm),
                    definition="(T⁺ − T⁻)/(T⁺ + T⁻)",
                )
            ]
        notes = (
            [
                f"{zeros} zero difference(s) were {'dropped' if config.zero_method == 'wilcox' else 'ranked (Pratt)'}."
            ]
            if zeros
            else []
        )
        h0 = f"differences ({label}) are symmetric about 0"
        return StatisticalResult(
            analysis_kind=self.id,
            variables={"first": [cols[0]], "second": cols[1:]},
            sample=SampleAccounting(
                n_rows=frame.n_rows,
                n_used=len(d),
                exclusions=excl,
                missing_policy=self.missing_policy,
            ),
            alpha=config.alpha,
            hypotheses=Hypotheses(
                null=h0,
                alternative=f"differences tend to be {'non-zero' if config.alternative == 'two-sided' else ('negative' if config.alternative == 'less' else 'positive')}",
                tail=config.alternative,
            ),
            tests=tests,
            effect_sizes=eff,
            estimates=[
                Estimate(
                    name=f"median({label})",
                    value=float(np.median(d)) if len(d) else None,
                    unit=frame[cols[0]].schema.unit,
                    undefined_reason=None if len(d) else "no pairs",
                )
            ],
            interpretation=[_p_text(tests[0].p_value, config.alpha, h0), *notes],
        )


# --- one-way ANOVA ------------------------------------------------------------------------
class AnovaConfig(TestConfig):
    outcome: VariableRef
    group_column: str
    welch: bool = Field(False, description="Welch's ANOVA (unequal variances)")
    post_hoc: Literal["none", "tukey", "pairwise_welch_holm"] = "tukey"
    alternative: Literal["two-sided"] = "two-sided"


def _anova_ss(arrays: list[Any]) -> tuple[float, float, float]:
    """(SS between, SS within, grand mean) with centring for accuracy (NIST StRD)."""
    allv = np.concatenate(arrays)
    shift = float(allv[0])
    centred = [a - shift for a in arrays]
    grand = float(np.mean(np.concatenate(centred)))
    grand = grand + float(np.mean(np.concatenate(centred) - grand))
    ssb = 0.0
    ssw = 0.0
    for a in centred:
        m = float(np.mean(a))
        m = m + float(np.mean(a - m))
        ssb += len(a) * (m - grand) ** 2
        ssw += float(np.sum((a - m) ** 2))
    return ssb, ssw, grand + shift


class AnovaMethod(FrameMethod):
    id = "test.anova_oneway"
    family = "inferential"
    title = "One-way ANOVA (classic / Welch) with post-hoc comparisons"
    purpose = "Tests whether k ≥ 2 independent groups have equal population means."
    roles = (
        VariableRole(name="outcome", description="Numeric outcome", scales=list(NUMERIC_SCALES)),
        VariableRole(
            name="group_column",
            description="Grouping column (2–50 groups)",
            scales=[MeasurementScale.NOMINAL, MeasurementScale.ORDINAL],
        ),
    )
    config_model = AnovaConfig
    assumptions = (
        INDEPENDENCE,
        Assumption(
            id="normality",
            statement="Residuals are approximately normal.",
            assessable=True,
            diagnostic="Shapiro–Wilk on residuals",
        ),
        Assumption(
            id="equal_variances",
            statement="Classic ANOVA assumes equal variances; Welch's ANOVA does not.",
            assessable=True,
            diagnostic="Brown–Forsythe",
        ),
    )
    sample_requirements = "≥ 2 groups, ≥ 1 observation each, N > k; Welch needs ≥ 2 per group."
    missing_policy = "Rows with a missing outcome or group are excluded and counted."
    computation = "Classic: sums of squares in centred float64 (validated on NIST StRD ANOVA). Welch: statsmodels anova_oneway(use_var='unequal'). Tukey: scipy.stats.tukey_hsd."
    outputs = (
        "F, df, p, η², ω², group summaries, post-hoc table with family-wise adjusted p and CIs",
    )
    interpretation_rules = (
        "A significant F indicates that not all means are equal, not which differ; see post-hoc comparisons.",
        "Post-hoc p-values are adjusted for the number of pairwise comparisons.",
    )
    limitations = (
        "One factor only; factorial/repeated-measures ANOVA is scheduled for a later phase.",
    )
    references = (
        SCIPY,
        Reference(
            citation="NIST Statistical Reference Datasets: analysis of variance.",
            url="https://www.itl.nist.gov/div898/strd/anova/anova.html",
        ),
        Reference(
            citation="Welch, B. L. (1951). On the comparison of several mean values: an alternative approach. Biometrika 38, 330–336."
        ),
        Reference(
            citation="Tukey, J. W. (1949). Comparing individual means in the analysis of variance. Biometrics 5(2), 99–114."
        ),
    )

    def validate(self, schema: DatasetSchema, config: AnovaConfig) -> list[Notice]:
        _require_outcome(schema, config.outcome, NUMERIC_SCALES)
        _check_group_column(schema, config.group_column)
        return []

    def columns(self, config: AnovaConfig) -> list[str]:
        return [config.outcome.column]

    def native_columns(self, config: AnovaConfig) -> list[str]:
        return [config.group_column]

    def compute(
        self, frame: Frame, config: AnovaConfig, ctx: ExecutionContext
    ) -> StatisticalResult:
        from scipy import stats  # noqa: PLC0415

        y = config.outcome.column
        labels, arrays, excl, used = _groups(frame, y, config.group_column, None, None)
        arrays = [a for a in arrays if len(a)]
        k, n = len(arrays), used
        unit = frame[y].schema.unit
        h0 = f"all {k} group means of {y} are equal"
        tests: list[TestStatistic] = []
        eff: list[EffectSize] = []
        tables = [_group_table(labels, arrays, unit)]
        checks: list[AssumptionCheck] = []
        if k < 2 or n <= k:
            tests = [
                _undefined_test("F", "need at least 2 groups and more observations than groups")
            ]
        else:
            ssb, ssw, _ = _anova_ss(arrays)
            df1, df2 = k - 1, n - k
            msb, msw = ssb / df1, ssw / df2
            sst = ssb + ssw
            if msw == 0:
                tests = [_undefined_test("F", "zero within-group variance")]
            else:
                f = msb / msw
                p = float(stats.f.sf(f, df1, df2))
                if config.welch:
                    from statsmodels.stats.oneway import anova_oneway  # noqa: PLC0415

                    if any(len(a) < 2 for a in arrays):
                        tests = [
                            _undefined_test(
                                "Welch F", "Welch's ANOVA needs ≥ 2 observations per group"
                            )
                        ]
                    else:
                        w = anova_oneway(arrays, use_var="unequal")
                        tests = [
                            TestStatistic(
                                name="Welch F",
                                statistic=float(w.statistic),
                                df=float(w.df[0]),
                                df2=float(w.df[1]),
                                p_value=float(w.pvalue),
                            )
                        ]
                else:
                    tests = [
                        TestStatistic(
                            name="F",
                            statistic=f,
                            df=float(df1),
                            df2=float(df2),
                            p_value=p,
                            exact=True,
                        )
                    ]
                eff = [
                    EffectSize(
                        name="η²",
                        value=ssb / sst if sst else None,
                        definition="SS_between / SS_total (descriptive; biased upward)",
                        undefined_reason=None if sst else "zero total variance",
                    ),
                    EffectSize(
                        name="ω²",
                        value=(ssb - df1 * msw) / (sst + msw),
                        definition="(SS_between − (k−1) MS_within) / (SS_total + MS_within); less biased",
                    ),
                ]
                tables.append(
                    ResultTable(
                        name="anova",
                        columns=["source", "df", "sum_sq", "mean_sq", "F", "p"],
                        rows=[
                            ["between groups", df1, ssb, msb, f, p],
                            ["within groups", df2, ssw, msw, None, None],
                            ["total", n - 1, sst, None, None, None],
                        ],
                        note="Classic ANOVA table (Welch's F, if selected, is in tests)."
                        if config.welch
                        else None,
                    )
                )
                resid = np.concatenate([a - np.mean(a) for a in arrays])
                checks = [_normality(resid, "residuals"), _levene(arrays, 0.05)]
                if config.post_hoc != "none" and k >= 3:
                    tables.append(self._post_hoc(config, labels, arrays))
        return StatisticalResult(
            analysis_kind=self.id,
            variables={"outcome": [y], "group_column": [config.group_column]},
            sample=SampleAccounting(
                n_rows=frame.n_rows,
                n_used=used,
                exclusions=excl,
                missing_policy=self.missing_policy,
            ),
            alpha=config.alpha,
            hypotheses=Hypotheses(
                null=h0, alternative="at least one group mean differs", tail="two-sided"
            ),
            tests=tests,
            effect_sizes=eff,
            tables=tables,
            assumption_checks=checks,
            interpretation=[_p_text(tests[0].p_value if tests else None, config.alpha, h0)],
            charts={"groups": _box_data(labels, arrays)},
        )

    def _post_hoc(self, config: AnovaConfig, labels: list[Any], arrays: list[Any]) -> ResultTable:
        from scipy import stats  # noqa: PLC0415
        from statsmodels.stats.multitest import multipletests  # noqa: PLC0415

        pairs = [(i, j) for i in range(len(arrays)) for j in range(i + 1, len(arrays))]
        rows = []
        if config.post_hoc == "tukey":
            res = stats.tukey_hsd(*arrays)
            ci = res.confidence_interval(confidence_level=config.ci_level)
            for i, j in pairs:
                rows.append(
                    [
                        labels[i],
                        labels[j],
                        float(np.mean(arrays[i]) - np.mean(arrays[j])),
                        None,
                        float(res.pvalue[i, j]),
                        float(ci.low[i, j]),
                        float(ci.high[i, j]),
                    ]
                )
            note = f"Tukey HSD (equal variances); p adjusted for {len(pairs)} comparisons; {int(config.ci_level * 100)}% simultaneous intervals."
        else:
            raw = []
            for i, j in pairs:
                r = stats.ttest_ind(arrays[i], arrays[j], equal_var=False)
                raw.append(float(r.pvalue))
                rows.append(
                    [
                        labels[i],
                        labels[j],
                        float(np.mean(arrays[i]) - np.mean(arrays[j])),
                        float(r.pvalue),
                        None,
                        None,
                        None,
                    ]
                )
            adj = multipletests(raw, method="holm")[1]
            for row, pa in zip(rows, adj, strict=True):
                row[4] = float(pa)
            note = f"Pairwise Welch t-tests, Holm-adjusted for {len(pairs)} comparisons (no simultaneous intervals)."
        return ResultTable(
            name="post_hoc",
            columns=[
                "group_1",
                "group_2",
                "mean_difference",
                "p_unadjusted",
                "p_adjusted",
                "ci_low",
                "ci_high",
            ],
            rows=rows,
            note=note,
        )


# --- Kruskal–Wallis ------------------------------------------------------------------------
class KruskalConfig(TestConfig):
    outcome: VariableRef
    group_column: str
    post_hoc: Literal["none", "pairwise_mann_whitney_holm"] = "pairwise_mann_whitney_holm"
    alternative: Literal["two-sided"] = "two-sided"


class KruskalMethod(FrameMethod):
    id = "test.kruskal"
    family = "inferential"
    title = "Kruskal–Wallis H test"
    purpose = "Rank-based test of whether k ≥ 2 independent groups come from the same distribution."
    roles = (
        VariableRole(
            name="outcome", description="Ordinal or numeric outcome", scales=list(ORDERED_SCALES)
        ),
        VariableRole(
            name="group_column",
            description="Grouping column",
            scales=[MeasurementScale.NOMINAL, MeasurementScale.ORDINAL],
        ),
    )
    config_model = KruskalConfig
    assumptions = (INDEPENDENCE,)
    sample_requirements = "≥ 2 non-empty groups; the χ² approximation is poor with < 5 per group."
    missing_policy = "Rows with a missing outcome or group are excluded and counted."
    computation = "scipy.stats.kruskal (tie-corrected χ² approximation)."
    outputs = ("H, df, p, ε² effect size, pairwise Mann–Whitney (Holm)",)
    interpretation_rules = (
        "A significant H indicates that at least one group tends to have larger values.",
    )
    limitations = ("Asymptotic p-value only.",)
    references = (
        SCIPY,
        Reference(
            citation="Kruskal, W. H. & Wallis, W. A. (1952). Use of ranks in one-criterion variance analysis. JASA 47, 583–621."
        ),
        Reference(
            citation="Tomczak, M. & Tomczak, E. (2014). The need to report effect size estimates revisited. Trends in Sport Sciences 1(21), 19–25."
        ),
    )

    def validate(self, schema: DatasetSchema, config: KruskalConfig) -> list[Notice]:
        _require_outcome(schema, config.outcome, ORDERED_SCALES)
        _check_group_column(schema, config.group_column)
        return []

    def columns(self, config: KruskalConfig) -> list[str]:
        return [config.outcome.column]

    def native_columns(self, config: KruskalConfig) -> list[str]:
        return [config.group_column]

    def compute(
        self, frame: Frame, config: KruskalConfig, ctx: ExecutionContext
    ) -> StatisticalResult:
        from scipy import stats  # noqa: PLC0415
        from statsmodels.stats.multitest import multipletests  # noqa: PLC0415

        y = config.outcome.column
        labels, arrays, excl, used = _groups(frame, y, config.group_column, None, None)
        k = len(arrays)
        h0 = f"the {k} groups have the same distribution of {y}"
        tables = [_group_table(labels, arrays, frame[y].schema.unit)]
        eff: list[EffectSize] = []
        if k < 2 or len(np.unique(np.concatenate(arrays))) < 2:
            tests = [_undefined_test("H", "need ≥ 2 groups and not all values equal")]
        else:
            r = stats.kruskal(*arrays)
            h = float(r.statistic)
            tests = [
                TestStatistic(
                    name="H", statistic=h, df=float(k - 1), p_value=float(r.pvalue), exact=False
                )
            ]
            eff = [
                EffectSize(
                    name="ε²",
                    value=h / (used - 1),
                    definition="H / (n − 1) (Tomczak & Tomczak 2014)",
                )
            ]
            if config.post_hoc != "none" and k >= 3:
                rows, raw = [], []
                for i in range(k):
                    for j in range(i + 1, k):
                        rr = stats.mannwhitneyu(arrays[i], arrays[j], alternative="two-sided")
                        raw.append(float(rr.pvalue))
                        ps = float(rr.statistic) / (len(arrays[i]) * len(arrays[j]))
                        rows.append(
                            [
                                labels[i],
                                labels[j],
                                float(rr.statistic),
                                2 * ps - 1,
                                float(rr.pvalue),
                                None,
                            ]
                        )
                for row, pa in zip(rows, multipletests(raw, method="holm")[1], strict=True):
                    row[5] = float(pa)
                tables.append(
                    ResultTable(
                        name="post_hoc",
                        columns=[
                            "group_1",
                            "group_2",
                            "U",
                            "rank_biserial_r",
                            "p_unadjusted",
                            "p_adjusted",
                        ],
                        rows=rows,
                        note=f"Pairwise Mann–Whitney, Holm-adjusted for {len(rows)} comparisons.",
                    )
                )
        return StatisticalResult(
            analysis_kind=self.id,
            variables={"outcome": [y], "group_column": [config.group_column]},
            sample=SampleAccounting(
                n_rows=frame.n_rows,
                n_used=used,
                exclusions=excl,
                missing_policy=self.missing_policy,
            ),
            alpha=config.alpha,
            hypotheses=Hypotheses(
                null=h0,
                alternative="at least one group tends to have larger values",
                tail="two-sided",
            ),
            tests=tests,
            effect_sizes=eff,
            tables=tables,
            interpretation=[_p_text(tests[0].p_value, config.alpha, h0)],
            charts={"groups": _box_data(labels, arrays)},
        )


__all__ = [
    "AnovaMethod",
    "IndependentTMethod",
    "KruskalMethod",
    "MannWhitneyMethod",
    "OneSampleTMethod",
    "PairedTMethod",
    "WilcoxonMethod",
]
