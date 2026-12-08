"""Difference-in-differences with explicit groups and time (P5A).

Model: Y = β0 + β1·G + β2·Post + δ·(G × Post) + ε, where G marks the treated group (an
explicit value of a group column) and Post marks periods ≥ an explicit start. δ is the DiD
estimate of the average effect on the treated in the post period, under parallel trends.
Standard errors are cluster-robust by unit when a unit column is given (else HC3).

Parallel-trends diagnostic: in pre-periods only, Y = a + b·G + c·t + d·(G × t); d is the
difference in linear pre-trends (cluster/HC3 SE). Evidence of differential pre-trends is
reported; a non-significant pre-trend does not prove parallel trends (low power, and
post-period trends are untestable).
"""

from __future__ import annotations

import datetime as dt
from pathlib import Path
from typing import Any, Literal

import numpy as np
from pydantic import Field

from axiom_engine.causal.ate import _key
from axiom_engine.contracts.envelope import Notice
from axiom_engine.contracts.schema import NUMERIC_TYPES, DatasetSchema, LogicalType
from axiom_engine.contracts.stats import (
    Assumption,
    AssumptionCheck,
    Estimate,
    Exclusion,
    MeasurementScale,
    Reference,
    ResultTable,
    SampleAccounting,
    StatisticalResult,
    TestStatistic,
    VariableRole,
)
from axiom_engine.errors import EngineError
from axiom_engine.execution.context import ExecutionContext
from axiom_engine.stats.core import StatMethod, StrictConfig, column_schema, load_frame

STATEMENTS: dict[str, str] = {
    "parallel_trends": "Without treatment, the treated and comparison groups would have followed parallel outcome trends in the post period.",
    "no_anticipation": "Outcomes before the start of treatment are not affected by the upcoming treatment.",
    "stable_composition": "Group membership and the composition of each group do not change because of the treatment.",
    "no_interference": "The treatment of one group does not affect the outcomes of the comparison group (no spillovers).",
}
AssumptionId = Literal[
    "parallel_trends", "no_anticipation", "stable_composition", "no_interference"
]
CARD = Reference(
    citation="Angrist, J. D., & Pischke, J.-S. (2009). Mostly Harmless Econometrics, ch. 5. Princeton University Press."
)
ROTH = Reference(
    citation="Roth, J. (2022). Pretest with caution: event-study estimates after testing for parallel trends. AER: Insights, 4(3), 305–322."
)


class DiDConfig(StrictConfig):
    outcome: str = Field(min_length=1, max_length=128)
    group: str = Field(
        min_length=1, max_length=128, description="Column identifying the treated group"
    )
    treated_value: str = Field(
        min_length=1, max_length=200, description="Value of the group column for treated units"
    )
    time: str = Field(min_length=1, max_length=128, description="Period column (date or number)")
    post_start: str = Field(
        min_length=1, max_length=40, description="First post-treatment period (ISO date or number)"
    )
    unit: str | None = Field(
        None, max_length=128, description="Unit identifier for cluster-robust SE"
    )
    confirmed_assumptions: list[AssumptionId] = Field(default_factory=list)
    alpha: float = Field(0.05, gt=0, lt=0.5)


def _time_key(v: Any) -> float:
    if isinstance(v, dt.datetime):
        return v.timestamp() if v.tzinfo else v.replace(tzinfo=dt.UTC).timestamp()
    if isinstance(v, dt.date):
        return float(v.toordinal())
    return float(v)


def _parse_start(raw: str, logical: LogicalType) -> float:
    try:
        if logical is LogicalType.DATE:
            return float(dt.date.fromisoformat(raw).toordinal())
        if logical in {LogicalType.TIMESTAMP, LogicalType.TIMESTAMP_TZ}:
            ts = dt.datetime.fromisoformat(raw)
            return (ts if ts.tzinfo else ts.replace(tzinfo=dt.UTC)).timestamp()
        return float(raw)
    except ValueError as exc:
        raise EngineError(
            "invalid_config",
            f"post_start '{raw}' does not match the time column type ({logical.value}).",
        ) from exc


def _ols(y: Any, X: Any, clusters: Any | None) -> Any:
    import statsmodels.api as sm  # noqa: PLC0415

    model = sm.OLS(y, X)
    if clusters is not None:
        codes = np.unique(clusters, return_inverse=True)[1]
        return model.fit(cov_type="cluster", cov_kwds={"groups": codes})
    return model.fit(cov_type="HC3")


class DiDMethod(StatMethod):
    id = "causal.did"
    family = "causal"
    title = "Difference-in-differences"
    purpose = "Estimates a treatment effect from a treated and a comparison group observed before and after treatment, under parallel trends."
    roles = (
        VariableRole(
            name="outcome",
            description="Outcome",
            scales=[MeasurementScale.INTERVAL, MeasurementScale.RATIO],
        ),
        VariableRole(
            name="group",
            description="Treated/comparison group",
            scales=[MeasurementScale.NOMINAL, MeasurementScale.BINARY],
        ),
        VariableRole(
            name="time",
            description="Period",
            scales=[MeasurementScale.INTERVAL, MeasurementScale.ORDINAL],
        ),
    )
    config_model = DiDConfig
    assumptions = tuple(
        Assumption(
            id=k,
            statement=v,
            assessable=k == "parallel_trends",
            diagnostic="pre-period trend difference" if k == "parallel_trends" else None,
        )
        for k, v in STATEMENTS.items()
    )
    sample_requirements = "Both groups observed in at least one pre and one post period; ≥ 2 pre-periods for the trend diagnostic."
    missing_policy = "Rows with a missing outcome, group, time (or unit) are excluded and counted."
    computation = "Two OLS fits (statsmodels); cluster-robust (unit) or HC3 SE."
    outputs = (
        "DiD estimate with interval",
        "2×2 means",
        "group means by period",
        "pre-trend diagnostic",
    )
    interpretation_rules = (
        "The estimate is causal only under the confirmed assumptions, notably parallel trends.",
        "A non-significant pre-trend test does not establish parallel trends.",
    )
    limitations = (
        "Single treatment start for all treated units; staggered adoption (heterogeneous timing) is not supported and would bias two-way designs.",
        "With few clusters (units), cluster-robust standard errors are unreliable.",
    )
    references = (CARD, ROTH)
    library = "statsmodels"

    def validate(self, schema: DatasetSchema, config: Any) -> list[Notice]:
        cfg: DiDConfig = config
        missing = sorted(set(STATEMENTS) - set(cfg.confirmed_assumptions))
        if missing:
            raise EngineError(
                "assumptions_not_confirmed",
                "Confirm every assumption before estimating: "
                + "; ".join(f"{k}: {STATEMENTS[k]}" for k in missing),
                {"missing": missing},
            )
        if column_schema(schema, cfg.outcome).logical_type not in NUMERIC_TYPES:
            raise EngineError(
                "invalid_variable",
                f"The outcome '{cfg.outcome}' must be numeric.",
                {"column": cfg.outcome},
            )
        tl = column_schema(schema, cfg.time).logical_type
        if tl not in NUMERIC_TYPES and tl not in {
            LogicalType.DATE,
            LogicalType.TIMESTAMP,
            LogicalType.TIMESTAMP_TZ,
        }:
            raise EngineError(
                "invalid_variable",
                f"The time column '{cfg.time}' must be a date, timestamp or number.",
                {"column": cfg.time},
            )
        _parse_start(cfg.post_start, tl)
        column_schema(schema, cfg.group)
        if cfg.unit:
            column_schema(schema, cfg.unit)
        if len({cfg.outcome, cfg.group, cfg.time, cfg.unit or cfg.time}) < 3:
            raise EngineError(
                "invalid_config", "Outcome, group and time must be different columns."
            )
        return []

    def execute(
        self, path: Path, schema: DatasetSchema, config: Any, ctx: ExecutionContext
    ) -> StatisticalResult:
        cfg: DiDConfig = config
        tl = column_schema(schema, cfg.time).logical_type
        start = _parse_start(cfg.post_start, tl)
        native = [cfg.group, cfg.time, *([cfg.unit] if cfg.unit else [])]
        frame = load_frame(path, schema, [cfg.outcome], ctx, native=native)
        valid = frame[cfg.outcome].valid & frame[cfg.group].valid & frame[cfg.time].valid
        if cfg.unit:
            valid &= frame[cfg.unit].valid
        excl = (
            [Exclusion(reason="missing outcome, group, time or unit", count=int((~valid).sum()))]
            if (~valid).any()
            else []
        )
        y = frame[cfg.outcome].values[valid].astype(float)
        g = np.asarray(
            [_key(v) == cfg.treated_value for v in frame[cfg.group].values[valid]], dtype=float
        )
        tk = np.asarray([_time_key(v) for v in frame[cfg.time].values[valid]])
        labels = {_time_key(v): _key(v) for v in frame[cfg.time].values[valid]}
        post = (tk >= start).astype(float)
        clusters = (
            np.asarray([_key(v) for v in frame[cfg.unit].values[valid]], dtype=object)
            if cfg.unit
            else None
        )
        cells = {(a, b): int(np.sum((g == a) & (post == b))) for a in (0, 1) for b in (0, 1)}
        if min(cells.values()) == 0:
            raise EngineError(
                "did_cells_empty",
                f"Each group needs pre and post observations; counts (group, post): {cells}. Check treated_value and post_start.",
            )
        X = np.column_stack([np.ones(len(y)), g, post, g * post])
        res = _ols(y, X, clusters)
        est, se = float(res.params[3]), float(res.bse[3])
        ci = res.conf_int(alpha=cfg.alpha)[3]
        means = {(a, b): float(y[(g == a) & (post == b)].mean()) for a in (0, 1) for b in (0, 1)}
        periods = sorted(set(tk.tolist()))
        by_period = [
            [
                labels[p],
                *[
                    float(y[(g == a) & (tk == p)].mean()) if np.any((g == a) & (tk == p)) else None
                    for a in (1, 0)
                ],
                p >= start,
            ]
            for p in periods
        ]
        pre = tk < start
        pre_periods = sorted(set(tk[pre].tolist()))
        checks: list[AssumptionCheck] = []
        trend_test = None
        if len(pre_periods) >= 2:
            idx = {p: i for i, p in enumerate(periods)}
            tt = np.asarray([idx[p] for p in tk[pre]], dtype=float)
            Xp = np.column_stack([np.ones(int(pre.sum())), g[pre], tt, g[pre] * tt])
            rp = _ols(y[pre], Xp, clusters[pre] if clusters is not None else None)
            d, pd_ = float(rp.params[3]), float(rp.pvalues[3])
            trend_test = TestStatistic(
                name="pre-trend difference (group × period, pre-periods)",
                statistic=float(rp.tvalues[3]),
                p_value=pd_,
            )
            checks.append(
                AssumptionCheck(
                    assumption_id="parallel_trends",
                    method=f"differential linear pre-trend over {len(pre_periods)} pre-periods",
                    statistic=d,
                    p_value=pd_,
                    finding="evidence_against" if pd_ < cfg.alpha else "no_evidence_against",
                    note=(
                        f"Pre-period trends differ by {d:.4g} per period (p = {pd_:.3g}); the parallel-trends assumption is doubtful."
                        if pd_ < cfg.alpha
                        else f"No evidence of differing pre-trends (difference {d:.4g} per period, p = {pd_:.3g}). This does not establish parallel trends: the test may lack power, and post-period trends cannot be tested."
                    ),
                )
            )
        else:
            checks.append(
                AssumptionCheck(
                    assumption_id="parallel_trends",
                    method="differential pre-trend",
                    finding="not_assessed",
                    note="Fewer than two pre-periods: pre-trends cannot be compared.",
                )
            )
        n_clusters = len(set(clusters.tolist())) if clusters is not None else None
        if n_clusters is not None and n_clusters < 30:
            checks.append(
                AssumptionCheck(
                    assumption_id="cluster_count",
                    method="number of clusters",
                    statistic=float(n_clusters),
                    finding="evidence_against",
                    note=f"Only {n_clusters} clusters: cluster-robust SEs are unreliable (consider wild-cluster bootstrap, not yet supported).",
                )
            )
        se_text = (
            f"cluster-robust by '{cfg.unit}' ({n_clusters} clusters)"
            if cfg.unit
            else "HC3 (no unit column: observations assumed independent)"
        )
        return StatisticalResult(
            analysis_kind="causal_did",
            variables={
                "outcome": [cfg.outcome],
                "group": [cfg.group],
                "time": [cfg.time],
                **({"unit": [cfg.unit]} if cfg.unit else {}),
            },
            sample=SampleAccounting(
                n_rows=frame.n_rows,
                n_used=len(y),
                exclusions=excl,
                missing_policy=self.missing_policy,
            ),
            alpha=cfg.alpha,
            tests=[
                TestStatistic(
                    name="Wald t (DiD = 0)",
                    statistic=float(res.tvalues[3]),
                    p_value=float(res.pvalues[3]),
                ),
                *([trend_test] if trend_test else []),
            ],
            estimates=[
                Estimate(
                    name="difference-in-differences",
                    value=est,
                    se=se,
                    ci_low=float(ci[0]),
                    ci_high=float(ci[1]),
                    ci_level=1 - cfg.alpha,
                    ci_method=f"normal, {se_text}",
                ),
                Estimate(name="treated: post − pre", value=means[(1, 1)] - means[(1, 0)]),
                Estimate(name="comparison: post − pre", value=means[(0, 1)] - means[(0, 0)]),
            ],
            tables=[
                ResultTable(
                    name="means_2x2",
                    columns=["group", "pre", "post", "post − pre", "n pre", "n post"],
                    rows=[
                        [
                            name,
                            means[(a, 0)],
                            means[(a, 1)],
                            means[(a, 1)] - means[(a, 0)],
                            cells[(a, 0)],
                            cells[(a, 1)],
                        ]
                        for name, a in (("treated", 1), ("comparison", 0))
                    ],
                    note="DiD = (treated post − pre) − (comparison post − pre).",
                ),
                ResultTable(
                    name="means_by_period",
                    columns=["period", "treated", "comparison", "post"],
                    rows=by_period,
                    note="Inspect pre-period trends visually; parallel trends cannot be verified for the post period.",
                ),
            ],
            assumption_checks=checks,
            interpretation=[
                f"DiD estimate = {est:.4g} ({100 * (1 - cfg.alpha):.0f}% CI {float(ci[0]):.4g} to {float(ci[1]):.4g}; SE {se_text}).",
                "This is the average effect on the treated group after treatment only if, without treatment, both groups would have trended in parallel, with no anticipation, stable composition and no spillovers.",
                "Pre-trend checks can reveal problems but cannot confirm the assumption.",
            ],
            charts={
                "by_period": {
                    "periods": [r[0] for r in by_period],
                    "treated": [r[1] for r in by_period],
                    "comparison": [r[2] for r in by_period],
                    "post_start": labels.get(
                        min((p for p in periods if p >= start), default=start), cfg.post_start
                    ),
                }
            },
        )
