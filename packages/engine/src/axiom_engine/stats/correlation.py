"""Correlation matrix (Pearson, Spearman, Kendall) with confidence intervals, p-values and an
explicit multiplicity policy across pairs."""

from __future__ import annotations

import math
from typing import Any, Literal

import numpy as np
from pydantic import Field, model_validator

from axiom_engine.contracts.envelope import Notice
from axiom_engine.contracts.schema import DatasetSchema
from axiom_engine.contracts.stats import (
    Assumption,
    Reference,
    ResultTable,
    SampleAccounting,
    StatisticalResult,
    VariableRef,
    VariableRole,
)
from axiom_engine.execution.context import ExecutionContext
from axiom_engine.stats.core import Frame, FrameMethod, StrictConfig
from axiom_engine.stats.inference import (
    NUMERIC_SCALES,
    ORDERED_SCALES,
    SCIPY,
    _missing,
    _require_outcome,
)

MAX_VARIABLES = 30


class CorrelationConfig(StrictConfig):
    variables: list[VariableRef] = Field(min_length=2, max_length=MAX_VARIABLES)
    method: Literal["pearson", "spearman", "kendall"] = "pearson"
    missing: Literal["pairwise", "listwise"] = "pairwise"
    p_adjust: Literal["holm", "bonferroni", "fdr_bh", "none"] = Field(
        "holm", description="Multiplicity policy across all pairs (required decision)"
    )
    alternative: Literal["two-sided", "less", "greater"] = "two-sided"
    alpha: float = Field(0.05, gt=0, lt=0.5)
    ci_level: float = Field(0.95, gt=0.5, lt=1)

    @model_validator(mode="after")
    def _distinct(self) -> CorrelationConfig:
        names = [v.column for v in self.variables]
        if len(set(names)) != len(names):
            raise ValueError("variables must be distinct")
        return self


def _ci(r: float, n: int, method: str, level: float) -> tuple[float | None, float | None, str]:
    """Fisher-z interval. SE: Pearson 1/√(n−3); Spearman √((1 + r²/2)/(n−3)) (Bonett &
    Wright 2000); Kendall √(0.437/(n−4)) (Fieller et al. 1957)."""
    from scipy import stats  # noqa: PLC0415

    if abs(r) >= 1:
        return None, None, "undefined for |r| = 1"
    if method == "kendall":
        if n < 5:
            return None, None, "needs n ≥ 5"
        se = math.sqrt(0.437 / (n - 4))
        label = "Fisher z, Fieller SE"
    else:
        if n < 4:
            return None, None, "needs n ≥ 4"
        se = math.sqrt((1 + r * r / 2) / (n - 3)) if method == "spearman" else 1 / math.sqrt(n - 3)
        label = "Fisher z" + (", Bonett–Wright SE" if method == "spearman" else "")
    z = math.atanh(r)
    q = float(stats.norm.ppf(1 - (1 - level) / 2))
    return math.tanh(z - q * se), math.tanh(z + q * se), label


class CorrelationMethod(FrameMethod):
    id = "corr.matrix"
    family = "inferential"
    title = "Correlation matrix (Pearson / Spearman / Kendall)"
    purpose = "Strength and direction of pairwise association between numeric (or ordinal) variables, with intervals and multiplicity-adjusted p-values."
    roles = (
        VariableRole(
            name="variables",
            description="2–30 variables",
            scales=list(ORDERED_SCALES),
            min_count=2,
            max_count=MAX_VARIABLES,
        ),
    )
    config_model = CorrelationConfig
    assumptions = (
        Assumption(
            id="independence", statement="Observations (rows) are independent.", assessable=False
        ),
        Assumption(
            id="linearity",
            statement="Pearson's r measures linear association only; Spearman and Kendall measure monotonic association.",
            assessable=False,
            diagnostic="Inspect the scatter plot",
        ),
        Assumption(
            id="bivariate_normality",
            statement="Pearson intervals and p-values assume approximate bivariate normality.",
            assessable=False,
        ),
    )
    sample_requirements = "n ≥ 3 complete pairs for r and p; ≥ 4 (5 for Kendall) for an interval."
    missing_policy = "Pairwise-complete (default; each pair reports its own n) or listwise (rows complete on all variables)."
    computation = "scipy.stats.pearsonr / spearmanr / kendalltau (τ-b) per pair; O(k² n) (Kendall O(k² n log n))."
    outputs = ("r, n, interval, p-value, adjusted p-value per pair; matrix of r",)
    interpretation_rules = (
        "Correlation is not causation; a correlation can arise from confounding, selection or chance.",
        "A non-significant correlation does not show the absence of an association.",
    )
    limitations = ("Outliers can dominate Pearson's r; compare with Spearman.",)
    references = (
        SCIPY,
        Reference(
            citation="Bonett, D. G. & Wright, T. A. (2000). Sample size requirements for estimating Pearson, Kendall and Spearman correlations. Psychometrika 65, 23–28."
        ),
        Reference(
            citation="Fieller, E. C., Hartley, H. O. & Pearson, E. S. (1957). Tests for rank correlation coefficients. Biometrika 44, 470–481."
        ),
    )

    def validate(self, schema: DatasetSchema, config: CorrelationConfig) -> list[Notice]:
        scales = NUMERIC_SCALES if config.method == "pearson" else ORDERED_SCALES
        for v in config.variables:
            _require_outcome(schema, v, scales)
        return []

    def columns(self, config: CorrelationConfig) -> list[str]:
        return [v.column for v in config.variables]

    def compute(
        self, frame: Frame, config: CorrelationConfig, ctx: ExecutionContext
    ) -> StatisticalResult:
        from scipy import stats  # noqa: PLC0415
        from statsmodels.stats.multitest import multipletests  # noqa: PLC0415

        names = self.columns(config)
        all_ok, excl = _missing(frame, names)
        if config.missing == "pairwise":
            excl = []
        fn = {"pearson": stats.pearsonr, "spearman": stats.spearmanr, "kendall": stats.kendalltau}[
            config.method
        ]
        rows: list[list[Any]] = []
        raw_p: list[float] = []
        p_index: list[int] = []
        k = len(names)
        matrix: list[list[float | None]] = [
            [1.0 if i == j else None for j in range(k)] for i in range(k)
        ]
        used = np.zeros(frame.n_rows, dtype=bool)
        for i in range(k):
            for j in range(i + 1, k):
                ctx.check_cancelled()
                ok = (
                    all_ok
                    if config.missing == "listwise"
                    else frame[names[i]].valid & frame[names[j]].valid
                )
                used |= ok
                x, y = frame[names[i]].values[ok], frame[names[j]].values[ok]
                n = len(x)
                r = p = lo = hi = None
                note = None
                if n < 3:
                    note = "fewer than 3 complete pairs"
                elif float(np.ptp(x)) == 0 or float(np.ptp(y)) == 0:
                    note = "a variable is constant"
                else:
                    res = fn(x, y, alternative=config.alternative)
                    r, p = float(res.statistic), float(res.pvalue)
                    lo, hi, ci_note = _ci(r, n, config.method, config.ci_level)
                    if lo is None:
                        note = f"interval {ci_note}"
                    matrix[i][j] = matrix[j][i] = r
                if p is not None and math.isfinite(p):
                    raw_p.append(p)
                    p_index.append(len(rows))
                rows.append([names[i], names[j], n, r, lo, hi, p, None, note])
        if raw_p and config.p_adjust != "none":
            for idx, pa in zip(
                p_index, multipletests(raw_p, method=config.p_adjust)[1], strict=True
            ):
                rows[idx][7] = float(pa)
        elif raw_p:
            for idx in p_index:
                rows[idx][7] = rows[idx][6]
        symbol = {"pearson": "r", "spearman": "ρ", "kendall": "τ_b"}[config.method]
        strongest = max(
            (r for r in rows if r[3] is not None), key=lambda r: abs(r[3]), default=None
        )
        interp = []
        if strongest:
            sig = strongest[7] is not None and strongest[7] < config.alpha
            interp.append(
                f"Strongest association: {strongest[0]} – {strongest[1]} ({symbol} = {strongest[3]:.3f}, n = {strongest[2]}"
                + (f", adjusted p = {strongest[7]:.3g}" if strongest[7] is not None else "")
                + ")"
                + (" — statistically distinguishable from 0 at α after adjustment." if sig else ".")
            )
        interp.append("Correlation is not causation.")
        if config.p_adjust == "none" and len(raw_p) > 1:
            interp.append(
                f"No multiplicity adjustment across {len(raw_p)} pairs: expect about {config.alpha * len(raw_p):.1f} false positives at α = {config.alpha} if no associations exist."
            )
        return StatisticalResult(
            analysis_kind=self.id,
            variables={"variables": names},
            sample=SampleAccounting(
                n_rows=frame.n_rows,
                n_used=int(np.sum(used)),
                exclusions=excl,
                missing_policy=self.missing_policy,
            ),
            alpha=config.alpha,
            tables=[
                ResultTable(
                    name="pairs",
                    columns=[
                        "variable_1",
                        "variable_2",
                        "n",
                        symbol,
                        "ci_low",
                        "ci_high",
                        "p",
                        "p_adjusted",
                        "note",
                    ],
                    rows=rows,
                    note=f"{config.method.capitalize()} ({config.missing}); {int(config.ci_level * 100)}% Fisher-z intervals; p adjusted by {config.p_adjust} over {len(raw_p)} pairs.",
                ),
                ResultTable(
                    name="matrix",
                    columns=["variable", *names],
                    rows=[[names[i], *matrix[i]] for i in range(k)],
                ),
            ],
            interpretation=interp,
            charts={"heatmap": {"variables": names, "values": matrix}},
        )


__all__ = ["CorrelationMethod"]
