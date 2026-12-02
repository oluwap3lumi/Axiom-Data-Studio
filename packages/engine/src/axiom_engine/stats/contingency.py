"""Tests of association for two categorical variables: Pearson chi-square test of
independence and Fisher's exact test (2×2). Counts are aggregated exactly in DuckDB."""

from __future__ import annotations

import math
from pathlib import Path
from typing import Any, Literal

import numpy as np
from pydantic import Field, model_validator

from axiom_engine.contracts.envelope import Notice
from axiom_engine.contracts.schema import DatasetSchema, LogicalType, quote_ident, quote_literal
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
    MAX_ROWS,
    StatMethod,
    StrictConfig,
    as_json_scalar,
    column_schema,
)
from axiom_engine.stats.inference import INDEPENDENCE, SCIPY, _p_text

MAX_LEVELS = 50
CATEGORICAL = [MeasurementScale.NOMINAL, MeasurementScale.ORDINAL, MeasurementScale.BINARY]
AGRESTI = Reference(citation="Agresti, A. (2013). Categorical Data Analysis (3rd ed.). Wiley.")


class _TwoWayConfig(StrictConfig):
    rows: VariableRef
    columns: VariableRef
    alpha: float = Field(0.05, gt=0, lt=0.5)

    @model_validator(mode="after")
    def _distinct(self) -> _TwoWayConfig:
        if self.rows.column == self.columns.column:
            raise ValueError("row and column variables must differ")
        return self


def _validate(schema: DatasetSchema, config: _TwoWayConfig) -> None:
    for v in (config.rows, config.columns):
        c = column_schema(schema, v.column)
        if c.logical_type in {LogicalType.FLOAT, LogicalType.DECIMAL}:
            raise EngineError(
                "invalid_variable",
                f"'{c.name}' is continuous; bin or recode it first.",
                {"column": c.name},
            )


def _table(
    path: Path, config: _TwoWayConfig, ctx: ExecutionContext
) -> tuple[list[Any], list[Any], Any, int, list[Exclusion]]:
    """(row levels, column levels, observed counts, n_rows, exclusions) — complete cases."""
    r, c = quote_ident(config.rows.column), quote_ident(config.columns.column)
    src = f"read_parquet({quote_literal(str(path))})"
    with ctx.connect() as con:
        row = con.execute(
            f"SELECT count(*), count(*) FILTER ({r} IS NULL OR {c} IS NULL) FROM {src}"
        ).fetchone()
        n_rows, n_null = (int(v) for v in (row or (0, 0)))
        if n_rows > MAX_ROWS:
            raise EngineError(
                "too_many_rows", f"The input has {n_rows:,} rows; the limit is {MAX_ROWS:,}."
            )
        cells = con.execute(
            f"SELECT {r}, {c}, count(*) FROM {src} WHERE {r} IS NOT NULL AND {c} IS NOT NULL GROUP BY ALL"
        ).fetchall()
    ctx.check_cancelled()
    rl = sorted({x[0] for x in cells}, key=lambda v: (str(type(v)), v))
    cl = sorted({x[1] for x in cells}, key=lambda v: (str(type(v)), v))
    if len(rl) > MAX_LEVELS or len(cl) > MAX_LEVELS:
        raise EngineError(
            "too_many_categories",
            f"At most {MAX_LEVELS} levels per variable ({len(rl)} × {len(cl)}).",
        )
    obs = np.zeros((len(rl), len(cl)), dtype=np.int64)
    ri, ci = {v: i for i, v in enumerate(rl)}, {v: i for i, v in enumerate(cl)}
    for a, b, n in cells:
        obs[ri[a], ci[b]] = int(n)
    excl = (
        [
            Exclusion(
                reason=f"'{config.rows.column}' or '{config.columns.column}' is NULL", count=n_null
            )
        ]
        if n_null
        else []
    )
    return [as_json_scalar(v) for v in rl], [as_json_scalar(v) for v in cl], obs, n_rows, excl


def _observed_table(
    rl: list[Any], cl: list[Any], obs: Any, name: str, rows_name: str
) -> ResultTable:
    return ResultTable(
        name=name,
        columns=[rows_name, *[str(c) for c in cl], "Total"],
        rows=[[rl[i], *[int(v) for v in obs[i]], int(obs[i].sum())] for i in range(len(rl))]
        + [["Total", *[int(v) for v in obs.sum(axis=0)], int(obs.sum())]],
    )


# --- chi-square test of independence ----------------------------------------------------
class ChiSquareConfig(_TwoWayConfig):
    yates: bool = Field(False, description="Yates continuity correction (2×2 tables only)")


class ChiSquareMethod(StatMethod):
    id = "test.chi_square"
    family = "inferential"
    title = "Chi-square test of independence"
    purpose = "Tests whether two categorical variables are associated (Pearson χ²)."
    roles = (
        VariableRole(name="rows", description="Categorical variable 1", scales=CATEGORICAL),
        VariableRole(name="columns", description="Categorical variable 2", scales=CATEGORICAL),
    )
    config_model = ChiSquareConfig
    assumptions = (
        INDEPENDENCE,
        Assumption(
            id="expected_counts",
            statement="The χ² approximation needs adequate expected counts (Cochran: no "
            "expected count < 1 and at most 20% below 5).",
            assessable=True,
            diagnostic="Expected counts are computed and checked",
        ),
    )
    sample_requirements = "A table with at least 2 rows and 2 columns with non-zero margins."
    missing_policy = "Rows where either variable is NULL are excluded and counted."
    computation = "Exact counts (DuckDB); scipy.stats.chi2_contingency."
    outputs = (
        "χ², df, p, Cramér's V (and bias-corrected), expected counts, adjusted standardized residuals",
    )
    interpretation_rules = (
        "Association is not causation; adjusted residuals beyond ±2 indicate cells that "
        "contribute most to the association.",
    )
    limitations = ("Ordinal structure is ignored (a trend test is scheduled for a later phase).",)
    references = (
        SCIPY,
        AGRESTI,
        Reference(
            citation="Bergsma, W. (2013). A bias-correction for Cramér's V and Tschuprow's T. J. Korean Stat. Soc. 42, 323–328."
        ),
    )

    def validate(self, schema: DatasetSchema, config: ChiSquareConfig) -> list[Notice]:
        _validate(schema, config)
        return []

    def execute(
        self, path: Path, schema: DatasetSchema, config: ChiSquareConfig, ctx: ExecutionContext
    ) -> StatisticalResult:
        from scipy import stats  # noqa: PLC0415

        rl, cl, obs, n_rows, excl = _table(path, config, ctx)
        rname, cname = config.rows.column, config.columns.column
        n = int(obs.sum())
        h0 = f"'{rname}' and '{cname}' are independent"
        tables = [_observed_table(rl, cl, obs, "observed", rname)]
        checks: list[AssumptionCheck] = []
        eff: list[EffectSize] = []
        r, c = obs.shape
        if r < 2 or c < 2 or (obs.sum(axis=0) == 0).any() or (obs.sum(axis=1) == 0).any():
            tests = [
                TestStatistic(
                    name="χ²",
                    statistic=None,
                    undefined_reason="the table needs ≥ 2 non-empty rows and columns",
                )
            ]
        else:
            yates = config.yates and r == 2 and c == 2
            res = stats.chi2_contingency(obs, correction=yates)
            plain = stats.chi2_contingency(obs, correction=False)
            chi2, p, dof, exp = (
                float(res.statistic),
                float(res.pvalue),
                int(res.dof),
                res.expected_freq,
            )
            tests = [
                TestStatistic(
                    name="χ²" + (" (Yates)" if yates else ""),
                    statistic=chi2,
                    df=float(dof),
                    p_value=p,
                    exact=False,
                )
            ]
            k = min(r, c) - 1
            v = math.sqrt(float(plain.statistic) / (n * k))
            phi2 = max(0.0, float(plain.statistic) / n - (r - 1) * (c - 1) / (n - 1))
            rc, cc = r - (r - 1) ** 2 / (n - 1), c - (c - 1) ** 2 / (n - 1)
            denom = min(rc, cc) - 1
            eff = [
                EffectSize(
                    name="Cramér's V",
                    value=v,
                    definition="√(χ² / (n·(min(r,c) − 1))) (uncorrected χ²)",
                ),
                EffectSize(
                    name="Cramér's V (bias-corrected)",
                    value=math.sqrt(phi2 / denom) if denom > 0 else None,
                    definition="Bergsma (2013) correction",
                    undefined_reason=None if denom > 0 else "table too small for the correction",
                ),
            ]
            low5 = float(np.mean(exp < 5))
            min_e = float(exp.min())
            bad = min_e < 1 or low5 > 0.2
            checks.append(
                AssumptionCheck(
                    assumption_id="expected_counts",
                    method="Cochran's rule",
                    statistic=min_e,
                    finding="evidence_against" if bad else "no_evidence_against",
                    note=f"Minimum expected count {min_e:.3g}; {low5:.0%} of cells below 5."
                    + (
                        " The χ² approximation may be unreliable; use Fisher's exact test (2×2) or combine sparse categories."
                        if bad
                        else ""
                    ),
                )
            )
            rs, cs = obs.sum(axis=1, keepdims=True) / n, obs.sum(axis=0, keepdims=True) / n
            adj = (obs - exp) / np.sqrt(exp * (1 - rs) * (1 - cs))
            tables.append(
                ResultTable(
                    name="expected",
                    columns=[rname, *[str(x) for x in cl]],
                    rows=[[rl[i], *[float(e) for e in exp[i]]] for i in range(r)],
                )
            )
            tables.append(
                ResultTable(
                    name="adjusted_residuals",
                    columns=[rname, *[str(x) for x in cl]],
                    rows=[[rl[i], *[float(e) for e in adj[i]]] for i in range(r)],
                    note="(O − E) / √(E·(1 − row share)·(1 − column share)); approximately N(0,1) under independence.",
                )
            )
        return StatisticalResult(
            analysis_kind=self.id,
            variables={"rows": [rname], "columns": [cname]},
            sample=SampleAccounting(
                n_rows=n_rows, n_used=n, exclusions=excl, missing_policy=self.missing_policy
            ),
            alpha=config.alpha,
            hypotheses=Hypotheses(
                null=h0, alternative="the variables are associated", tail="two-sided"
            ),
            tests=tests,
            effect_sizes=eff,
            tables=tables,
            assumption_checks=checks,
            interpretation=[
                _p_text(tests[0].p_value, config.alpha, h0),
                "Association is not causation.",
            ],
        )


# --- Fisher's exact test (2×2) -----------------------------------------------------------
class FisherConfig(_TwoWayConfig):
    alternative: Literal["two-sided", "less", "greater"] = "two-sided"
    ci_level: float = Field(0.95, gt=0.5, lt=1)


class FisherMethod(StatMethod):
    id = "test.fisher_exact"
    family = "inferential"
    title = "Fisher's exact test (2×2)"
    purpose = "Exact test of association in a 2×2 table, with the conditional maximum-likelihood odds ratio."
    roles = ChiSquareMethod.roles
    config_model = FisherConfig
    assumptions = (
        INDEPENDENCE,
        Assumption(
            id="fixed_margins",
            statement="The test conditions on the observed margins (conservative when margins are not fixed by design).",
            assessable=False,
        ),
    )
    sample_requirements = "Exactly 2 levels per variable."
    missing_policy = "Rows where either variable is NULL are excluded and counted."
    computation = "Exact counts (DuckDB); scipy.stats.fisher_exact and scipy.stats.contingency.odds_ratio (conditional)."
    outputs = ("p (exact), sample odds ratio, conditional MLE odds ratio with exact CI",)
    interpretation_rules = (
        "Odds ratio = odds of the first column level in the first row level relative to the second row level.",
    )
    limitations = ("2×2 only.",)
    references = (SCIPY, AGRESTI)

    def validate(self, schema: DatasetSchema, config: FisherConfig) -> list[Notice]:
        _validate(schema, config)
        return []

    def execute(
        self, path: Path, schema: DatasetSchema, config: FisherConfig, ctx: ExecutionContext
    ) -> StatisticalResult:
        from scipy import stats  # noqa: PLC0415
        from scipy.stats.contingency import odds_ratio  # noqa: PLC0415

        rl, cl, obs, n_rows, excl = _table(path, config, ctx)
        if obs.shape != (2, 2):
            raise EngineError(
                "not_2x2",
                f"Fisher's exact test here needs a 2×2 table; got {obs.shape[0]}×{obs.shape[1]} (use the chi-square test).",
            )
        rname, cname = config.rows.column, config.columns.column
        h0 = f"'{rname}' and '{cname}' are independent (odds ratio = 1)"
        res = stats.fisher_exact(obs, alternative=config.alternative)
        est: list[Estimate] = []
        sample_or = float(res.statistic)
        orr = odds_ratio(obs, kind="conditional")
        ci = orr.confidence_interval(
            confidence_level=config.ci_level, alternative=config.alternative
        )
        est = [
            Estimate(
                name="odds ratio (conditional MLE)",
                value=float(orr.statistic),
                ci_low=float(ci.low),
                ci_high=float(ci.high) if math.isfinite(ci.high) else None,
                ci_level=config.ci_level,
                ci_method="exact (conditional)",
            ),
            Estimate(
                name="odds ratio (sample)",
                value=sample_or if math.isfinite(sample_or) else None,
                undefined_reason=None if math.isfinite(sample_or) else "a cell is zero",
            ),
        ]
        a, b, c, d = (int(v) for v in obs.ravel())
        return StatisticalResult(
            analysis_kind=self.id,
            variables={"rows": [rname], "columns": [cname]},
            sample=SampleAccounting(
                n_rows=n_rows,
                n_used=int(obs.sum()),
                exclusions=excl,
                missing_policy=self.missing_policy,
            ),
            alpha=config.alpha,
            hypotheses=Hypotheses(
                null=h0,
                alternative="odds ratio "
                + {"two-sided": "≠ 1", "less": "< 1", "greater": "> 1"}[config.alternative],
                tail=config.alternative,
            ),
            tests=[
                TestStatistic(
                    name="Fisher exact",
                    statistic=sample_or if math.isfinite(sample_or) else None,
                    p_value=float(res.pvalue),
                    exact=True,
                    undefined_reason=None
                    if math.isfinite(sample_or)
                    else "sample odds ratio infinite (zero cell); the p-value is still exact",
                )
            ],
            estimates=est,
            tables=[_observed_table(rl, cl, obs, "observed", rname)],
            interpretation=[
                _p_text(float(res.pvalue), config.alpha, h0),
                f"Odds ratio compares the odds of '{cl[0]}' for '{rl[0]}' vs '{rl[1]}' (a·d / b·c = {a}·{d} / {b}·{c}).",
            ],
        )


__all__ = ["ChiSquareMethod", "FisherMethod"]
