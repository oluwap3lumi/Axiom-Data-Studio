"""Resampling inference (seeded bootstrap intervals, permutation tests) and multiple-testing
correction of a column of p-values.

Reproducibility: every resampling method takes an explicit integer ``seed`` (recorded in the
envelope's provenance); the same seed, data and library versions give the same result.
Resource bounds: work (observations × resamples) is capped; larger requests are refused.
"""

from __future__ import annotations

import math
from collections.abc import Callable
from typing import Any, Literal

import numpy as np
from pydantic import Field, JsonValue

from axiom_engine.contracts.envelope import Notice
from axiom_engine.contracts.schema import DatasetSchema
from axiom_engine.contracts.stats import (
    Assumption,
    Estimate,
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
)
from axiom_engine.stats.inference import (
    INDEPENDENCE,
    NUMERIC_SCALES,
    SCIPY,
    TAIL_TEXT,
    _check_group_column,
    _groups,
    _missing,
    _p_text,
    _require_outcome,
)

MAX_WORK = 2_000_000_000  # observations × resamples
EFRON = Reference(
    citation="Efron, B. & Tibshirani, R. J. (1993). An Introduction to the Bootstrap. Chapman & Hall."
)
STATISTICS: dict[str, Callable[..., Any]] = {
    "mean": np.mean,
    "median": np.median,
    "sd": lambda a, axis: np.std(a, axis=axis, ddof=1),
}


def _bounded(n: int, resamples: int) -> None:
    if n * resamples > MAX_WORK:
        raise EngineError(
            "resampling_too_large",
            f"{n:,} observations × {resamples:,} resamples exceeds the bound of {MAX_WORK:,}; "
            "reduce the number of resamples or aggregate the data.",
        )


def _batch(n: int) -> int:
    return max(1, 25_000_000 // max(n, 1))  # ≈ 200 MB of float64 per vectorised batch


# --- bootstrap confidence interval -------------------------------------------------------
class BootstrapConfig(StrictConfig):
    variable: VariableRef
    statistic: Literal["mean", "median", "sd"] = "mean"
    group_column: str | None = Field(
        None,
        description="If set, the interval is for statistic(first group) − statistic(second group)",
    )
    groups: list[JsonValue] | None = Field(None, min_length=2, max_length=2)
    method: Literal["BCa", "percentile", "basic"] = "BCa"
    n_resamples: int = Field(9999, ge=999, le=100_000)
    ci_level: float = Field(0.95, gt=0.5, lt=1)
    seed: int = Field(
        0, ge=0, le=2**32 - 1, description="Random seed (recorded for reproducibility)"
    )


class BootstrapMethod(FrameMethod):
    id = "test.bootstrap_ci"
    family = "inferential"
    title = "Bootstrap confidence interval"
    purpose = "Seeded nonparametric bootstrap interval for a mean, median or SD, or for the difference between two independent groups."
    roles = (
        VariableRole(name="variable", description="Numeric variable", scales=list(NUMERIC_SCALES)),
        VariableRole(
            name="group_column",
            description="Optional two-group column",
            scales=[MeasurementScale.NOMINAL, MeasurementScale.BINARY],
            min_count=0,
        ),
    )
    config_model = BootstrapConfig
    assumptions = (
        INDEPENDENCE,
        Assumption(
            id="representative",
            statement="The sample represents the population (resampling cannot correct bias in how data were collected).",
            assessable=False,
        ),
    )
    sample_requirements = "≥ 2 observations per sample (BCa needs enough distinct values)."
    missing_policy = "NULL and non-finite values are excluded and counted."
    computation = (
        "scipy.stats.bootstrap (vectorised, batched); work bounded to 2·10⁹ observation-resamples."
    )
    outputs = ("point estimate, bootstrap SE, interval, seed and resample count",)
    interpretation_rules = (
        "Bootstrap intervals can be inaccurate for very small samples and for statistics like the median with heavy ties.",
    )
    limitations = ("Independent observations only (no block bootstrap for time series).",)
    references = (SCIPY, EFRON)

    def validate(self, schema: DatasetSchema, config: BootstrapConfig) -> list[Notice]:
        _require_outcome(schema, config.variable, NUMERIC_SCALES)
        if config.group_column:
            _check_group_column(schema, config.group_column)
        elif config.groups:
            raise EngineError("invalid_config", "'groups' needs a group_column.")
        return []

    def columns(self, config: BootstrapConfig) -> list[str]:
        return [config.variable.column]

    def native_columns(self, config: BootstrapConfig) -> list[str]:
        return [config.group_column] if config.group_column else []

    def compute(
        self, frame: Frame, config: BootstrapConfig, ctx: ExecutionContext
    ) -> StatisticalResult:
        from scipy import stats  # noqa: PLC0415

        y = config.variable.column
        stat = STATISTICS[config.statistic]
        unit = frame[y].schema.unit
        if config.group_column:
            labels, samples, excl, used = _groups(frame, y, config.group_column, config.groups, 2)
            name = f"{config.statistic}({y} | {labels[0]}) − {config.statistic}({y} | {labels[1]})"

            def fn(a: Any, b: Any, axis: int = -1) -> Any:
                return stat(a, axis=axis) - stat(b, axis=axis)

            data: tuple[Any, ...] = tuple(samples)
        else:
            ok, excl = _missing(frame, [y])
            samples = [frame[y].values[ok]]
            used = len(samples[0])
            name = f"{config.statistic}({y})"

            def fn(a: Any, axis: int = -1) -> Any:  # type: ignore[misc]
                return stat(a, axis=axis)

            data = (samples[0],)
        n_total = sum(len(s) for s in samples)
        _bounded(n_total, config.n_resamples)
        if config.method == "BCa" and n_total * n_total > MAX_WORK:
            # BCa's acceleration needs a jackknife: n evaluations over n − 1 points (O(n²)).
            raise EngineError(
                "resampling_too_large",
                f"BCa needs a jackknife over {n_total:,} observations (≈{n_total * n_total:,.0f} operations), "
                f"above the bound of {MAX_WORK:,}. Use the percentile or basic method for samples "
                f"this large (they differ little from BCa when n is large).",
            )
        if any(len(s) < 2 for s in samples):
            est = Estimate(
                name=name,
                value=None,
                unit=unit,
                undefined_reason="each sample needs at least 2 observations",
            )
        else:
            point = float(fn(*data))
            rng = np.random.default_rng(config.seed)
            res = stats.bootstrap(
                data,
                fn,
                vectorized=True,
                axis=-1,
                method=config.method,
                n_resamples=config.n_resamples,
                confidence_level=config.ci_level,
                random_state=rng,
                batch=_batch(n_total),
            )
            lo, hi = (
                finite_or_none(res.confidence_interval.low),
                finite_or_none(res.confidence_interval.high),
            )
            est = Estimate(
                name=name,
                value=point,
                se=finite_or_none(res.standard_error),
                ci_low=lo,
                ci_high=hi,
                ci_level=config.ci_level,
                ci_method=f"bootstrap {config.method}, {config.n_resamples} resamples, seed {config.seed}",
                unit=unit,
                undefined_reason=None
                if lo is not None
                else "the bootstrap distribution is degenerate (too few distinct values)",
            )
        ctx.check_cancelled()
        return StatisticalResult(
            analysis_kind=self.id,
            variables={
                "variable": [y],
                "group_column": [config.group_column] if config.group_column else [],
            },
            sample=SampleAccounting(
                n_rows=frame.n_rows,
                n_used=used,
                exclusions=excl,
                missing_policy=self.missing_policy,
            ),
            estimates=[est],
            interpretation=[
                f"{int(config.ci_level * 100)}% bootstrap interval for {name}: "
                + (
                    f"[{est.ci_low:.6g}, {est.ci_high:.6g}]"
                    if est.ci_low is not None and est.ci_high is not None
                    else "undefined"
                )
                + f". Re-running with seed {config.seed} reproduces it exactly; a different seed gives a slightly different interval (Monte-Carlo error)."
            ],
        )


# --- permutation test ------------------------------------------------------------------
class PermutationConfig(StrictConfig):
    outcome: VariableRef
    group_column: str
    groups: list[JsonValue] | None = Field(None, min_length=2, max_length=2)
    statistic: Literal["mean_difference", "median_difference"] = "mean_difference"
    alternative: Literal["two-sided", "less", "greater"] = "two-sided"
    alpha: float = Field(0.05, gt=0, lt=0.5)
    n_resamples: int = Field(9999, ge=999, le=100_000)
    seed: int = Field(0, ge=0, le=2**32 - 1)


class PermutationMethod(FrameMethod):
    id = "test.permutation"
    family = "inferential"
    title = "Permutation test (two independent groups)"
    purpose = "Tests a difference in means or medians between two groups by re-randomising group labels; exact when all permutations are enumerated."
    roles = (
        VariableRole(name="outcome", description="Numeric outcome", scales=list(NUMERIC_SCALES)),
        VariableRole(
            name="group_column",
            description="Two-group column",
            scales=[MeasurementScale.NOMINAL, MeasurementScale.BINARY],
        ),
    )
    config_model = PermutationConfig
    assumptions = (
        Assumption(
            id="exchangeability",
            statement="Under H0, group labels are exchangeable (e.g. random assignment, or identical distributions).",
            assessable=False,
        ),
    )
    sample_requirements = "≥ 1 observation per group."
    missing_policy = "Rows with a missing outcome or group are excluded and counted."
    computation = "scipy.stats.permutation_test; exact enumeration when the number of distinct label permutations ≤ n_resamples, otherwise seeded Monte Carlo."
    outputs = ("observed difference, p-value (exact or Monte Carlo), seed",)
    interpretation_rules = (
        "With Monte Carlo resampling the p-value has simulation error; it never reaches exactly 0.",
    )
    limitations = ()
    references = (
        SCIPY,
        Reference(
            citation="Good, P. I. (2005). Permutation, Parametric and Bootstrap Tests of Hypotheses (3rd ed.). Springer."
        ),
    )

    def validate(self, schema: DatasetSchema, config: PermutationConfig) -> list[Notice]:
        _require_outcome(schema, config.outcome, NUMERIC_SCALES)
        _check_group_column(schema, config.group_column)
        return []

    def columns(self, config: PermutationConfig) -> list[str]:
        return [config.outcome.column]

    def native_columns(self, config: PermutationConfig) -> list[str]:
        return [config.group_column]

    def compute(
        self, frame: Frame, config: PermutationConfig, ctx: ExecutionContext
    ) -> StatisticalResult:
        from scipy import stats  # noqa: PLC0415

        y = config.outcome.column
        labels, (a, b), excl, used = _groups(frame, y, config.group_column, config.groups, 2)
        _bounded(len(a) + len(b), config.n_resamples)
        f = np.mean if config.statistic == "mean_difference" else np.median

        def stat(x: Any, z: Any, axis: int = -1) -> Any:
            return f(x, axis=axis) - f(z, axis=axis)

        h0 = f"the distribution of {y} is the same in {labels[0]} and {labels[1]}"
        if len(a) == 0 or len(b) == 0:
            tests = [
                TestStatistic(
                    name=config.statistic, statistic=None, undefined_reason="a group is empty"
                )
            ]
        else:
            n_perm = math.comb(len(a) + len(b), len(a))
            exact = n_perm <= config.n_resamples
            res = stats.permutation_test(
                (a, b),
                stat,
                permutation_type="independent",
                vectorized=True,
                n_resamples=config.n_resamples,
                alternative=config.alternative,
                random_state=np.random.default_rng(config.seed),
                batch=_batch(len(a) + len(b)),
            )
            tests = [
                TestStatistic(
                    name=config.statistic,
                    statistic=float(res.statistic),
                    p_value=float(res.pvalue),
                    exact=exact,
                )
            ]
        ctx.check_cancelled()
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
                alternative=f"{config.statistic} ({labels[0]} − {labels[1]}) {TAIL_TEXT[config.alternative]} 0",
                tail=config.alternative,
            ),
            tests=tests,
            estimates=[
                Estimate(
                    name=f"{config.statistic} ({labels[0]} − {labels[1]})",
                    value=tests[0].statistic,
                    unit=frame[y].schema.unit,
                    undefined_reason=tests[0].undefined_reason,
                )
            ],
            interpretation=[
                _p_text(tests[0].p_value, config.alpha, h0),
                (
                    "Exact: all distinct label permutations were enumerated."
                    if tests[0].exact
                    else f"Monte Carlo with {config.n_resamples} resamples, seed {config.seed}."
                ),
            ],
        )


# --- multiple-testing correction -----------------------------------------------------------
CORRECTIONS = {
    "bonferroni": "Bonferroni (FWER)",
    "holm": "Holm step-down (FWER)",
    "hochberg": "Hochberg step-up (FWER; assumes independence or positive dependence)",
    "sidak": "Šidák (FWER; assumes independence)",
    "holm-sidak": "Holm–Šidák (FWER)",
    "fdr_bh": "Benjamini–Hochberg (FDR; independence or positive dependence)",
    "fdr_by": "Benjamini–Yekutieli (FDR; arbitrary dependence)",
}


class PAdjustConfig(StrictConfig):
    p_column: str
    label_column: str | None = None
    method: Literal["bonferroni", "holm", "hochberg", "sidak", "holm-sidak", "fdr_bh", "fdr_by"] = (
        "holm"
    )
    alpha: float = Field(0.05, gt=0, lt=0.5)


class PAdjustMethod(FrameMethod):
    id = "test.p_adjust"
    family = "inferential"
    title = "Multiple-testing correction"
    purpose = "Adjusts a column of p-values from a family of tests for multiplicity (family-wise error or false discovery rate)."
    roles = (
        VariableRole(
            name="p_column",
            description="Column of p-values in [0, 1]",
            scales=[MeasurementScale.RATIO],
        ),
        VariableRole(
            name="label_column",
            description="Optional test labels",
            scales=[MeasurementScale.NOMINAL],
            min_count=0,
        ),
    )
    config_model = PAdjustConfig
    assumptions = (
        Assumption(
            id="family",
            statement="The rows form one pre-specified family of tests; adding or removing tests after seeing results invalidates the correction.",
            assessable=False,
        ),
    )
    sample_requirements = "≥ 1 p-value."
    missing_policy = "NULL p-values are excluded and counted (the family size is the number of non-missing p-values)."
    computation = "statsmodels.stats.multitest.multipletests."
    outputs = ("adjusted p-value and decision at α for each test",)
    interpretation_rules = (
        "FWER methods control the chance of any false positive; FDR methods control the expected share of false positives among rejections.",
    )
    limitations = ("Values outside [0, 1] are rejected.",)
    references = (
        Reference(
            citation="Holm, S. (1979). A simple sequentially rejective multiple test procedure. Scand. J. Statist. 6, 65–70."
        ),
        Reference(
            citation="Benjamini, Y. & Hochberg, Y. (1995). Controlling the false discovery rate. JRSS B 57, 289–300."
        ),
        Reference(
            citation="Benjamini, Y. & Yekutieli, D. (2001). The control of the false discovery rate in multiple testing under dependency. Ann. Statist. 29, 1165–1188."
        ),
    )

    def validate(self, schema: DatasetSchema, config: PAdjustConfig) -> list[Notice]:
        _require_outcome(
            schema,
            VariableRef(column=config.p_column),
            (MeasurementScale.RATIO, MeasurementScale.INTERVAL),
        )
        if config.label_column:
            column_schema(schema, config.label_column)
        return []

    def columns(self, config: PAdjustConfig) -> list[str]:
        return [config.p_column]

    def native_columns(self, config: PAdjustConfig) -> list[str]:
        return [config.label_column] if config.label_column else []

    def compute(
        self, frame: Frame, config: PAdjustConfig, ctx: ExecutionContext
    ) -> StatisticalResult:
        from statsmodels.stats.multitest import multipletests  # noqa: PLC0415

        ok, excl = _missing(frame, [config.p_column])
        p = frame[config.p_column].values[ok]
        bad = int(np.sum((p < 0) | (p > 1)))
        if bad:
            raise EngineError(
                "invalid_p_values",
                f"{bad} value(s) in '{config.p_column}' are outside [0, 1].",
                {"column": config.p_column},
            )
        rows_idx = np.nonzero(ok)[0]
        labels = frame[config.label_column].values[ok] if config.label_column else rows_idx + 1
        if len(p) == 0:
            adj, rej = np.array([]), np.array([], dtype=bool)
        else:
            rej, adj, _, _ = multipletests(p, alpha=config.alpha, method=config.method)
        rows = [
            [as_json_scalar(lab), float(pv), float(pa), bool(r)]
            for lab, pv, pa, r in zip(labels, p, adj, rej, strict=True)
        ]
        return StatisticalResult(
            analysis_kind=self.id,
            variables={
                "p_column": [config.p_column],
                "label_column": [config.label_column] if config.label_column else [],
            },
            sample=SampleAccounting(
                n_rows=frame.n_rows,
                n_used=len(p),
                exclusions=excl,
                missing_policy=self.missing_policy,
            ),
            alpha=config.alpha,
            tables=[
                ResultTable(
                    name="adjusted",
                    columns=[config.label_column or "row_number", "p", "p_adjusted", "reject"],
                    rows=rows,
                    note=f"{CORRECTIONS[config.method]}; family size m = {len(p)}; reject = p_adjusted < α = {config.alpha}.",
                )
            ],
            interpretation=[
                f"{int(np.sum(rej))} of {len(p)} hypotheses rejected at α = {config.alpha} after {CORRECTIONS[config.method]} correction."
            ],
        )


__all__ = ["BootstrapMethod", "PAdjustMethod", "PermutationMethod"]
