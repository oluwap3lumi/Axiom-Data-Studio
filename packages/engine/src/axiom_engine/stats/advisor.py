"""Deterministic Statistical Method Advisor (no LLM, never executes anything).

Given an analysis goal and the roles of the chosen variables, the advisor applies a
documented rule table (docs/methods/advisor.md) to the variables' declared measurement
scales and a few structural facts read from the snapshot (number of groups, group sizes,
number of distinct outcome values, expected counts of a 2×2 table). It returns ranked
recommendations with a prefilled configuration, the rules that fired, the assumptions to
check and caveats. The user reviews and confirms the configuration before anything runs.

Deliberately *not* used to choose a method: normality or equal-variance pre-tests. Choosing
a test based on a preliminary test of the same data distorts error rates; robust defaults
(Welch) are recommended instead, and assumption diagnostics are reported with each result.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, JsonValue

from axiom_engine.contracts.schema import (
    NUMERIC_TYPES,
    TEMPORAL_TYPES,
    DatasetSchema,
    LogicalType,
    quote_ident,
    quote_literal,
)
from axiom_engine.contracts.stats import MeasurementScale
from axiom_engine.errors import EngineError
from axiom_engine.execution.context import ExecutionContext
from axiom_engine.stats.core import MAX_ROWS, as_json_scalar, column_schema, scale_of

RULES_VERSION = "advisor-rules/1"
Goal = Literal[
    "describe",
    "compare_groups",
    "compare_paired",
    "compare_to_value",
    "relationship",
    "predict",
    "association",
    "kpi_trend",
    "kpi_breakdown",
    "anomalies",
    "missing_data",
    "outliers",
]
GOALS: dict[str, str] = {
    "describe": "Describe a variable (centre, spread, distribution)",
    "compare_groups": "Compare an outcome between independent groups",
    "compare_paired": "Compare two paired measurements (before/after, matched)",
    "compare_to_value": "Compare a mean with a reference value",
    "relationship": "Measure the association between two variables",
    "predict": "Model an outcome from several predictors (regression)",
    "association": "Test whether two categorical variables are associated",
    "kpi_trend": "Track a metric over time",
    "kpi_breakdown": "Break a metric down by a dimension",
    "anomalies": "Screen a metric over time for unusual periods",
    "missing_data": "Summarise missing data",
    "outliers": "Screen a numeric variable for outliers",
}
GOAL_ROLES: dict[str, list[str]] = {
    "describe": ["outcome"],
    "compare_groups": ["outcome", "group"],
    "compare_paired": ["outcome", "second"],
    "compare_to_value": ["outcome", "value"],
    "relationship": ["outcome", "second"],
    "predict": ["outcome", "predictors"],
    "association": ["outcome", "group"],
    "kpi_trend": ["time_column", "outcome?"],
    "kpi_breakdown": ["group", "outcome?"],
    "anomalies": ["time_column", "outcome?"],
    "missing_data": ["outcome?", "group?"],
    "outliers": ["outcome"],
}
MAX_LEVEL_SCAN = 50
NUMERIC = (MeasurementScale.INTERVAL, MeasurementScale.RATIO)
CATEGORICAL = (MeasurementScale.NOMINAL, MeasurementScale.BINARY)


class AdvisorGoal(BaseModel):
    model_config = ConfigDict(extra="forbid")

    goal: Goal
    title: str
    roles: list[str] = Field(description="Required roles; a trailing '?' marks an optional role")


def advisor_goals() -> list[AdvisorGoal]:
    return [AdvisorGoal(goal=g, title=t, roles=GOAL_ROLES[g]) for g, t in GOALS.items()]


class AdvisorRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    goal: Goal
    outcome: str | None = Field(None, description="Outcome / main variable")
    outcome_scale: MeasurementScale | None = Field(
        None, description="Declared scale (overrides the type default)"
    )
    group: str | None = Field(None, description="Grouping or second categorical variable")
    second: str | None = Field(
        None, description="Second measurement (paired) or second variable (relationship)"
    )
    predictors: list[str] = Field(default_factory=list, max_length=50)
    value: float | None = Field(None, description="Reference value (compare_to_value)")
    time_column: str | None = None


class Recommendation(BaseModel):
    model_config = ConfigDict(extra="forbid")

    rank: int
    method_id: str
    title: str
    primary: bool
    config: dict[str, JsonValue]
    rationale: list[str]
    check: list[str] = Field(
        default_factory=list, description="Assumptions to review in the result"
    )
    caveats: list[str] = Field(default_factory=list)


class AdvisorResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    goal: Goal
    goal_title: str
    facts: dict[str, JsonValue]
    recommendations: list[Recommendation]
    notes: list[str]
    rules_version: str = RULES_VERSION


def _missing(what: str) -> EngineError:
    return EngineError("advisor_missing_role", f"This goal needs {what}.")


def _facts(
    path: Path, schema: DatasetSchema, req: AdvisorRequest, ctx: ExecutionContext
) -> dict[str, Any]:
    src = f"read_parquet({quote_literal(str(path))})"
    facts: dict[str, Any] = {}
    with ctx.connect() as con:
        row = con.execute(f"SELECT count(*) FROM {src}").fetchone()
        n = int(row[0]) if row else 0
        if n > MAX_ROWS:
            raise EngineError(
                "too_many_rows", f"The input has {n:,} rows; the limit is {MAX_ROWS:,}."
            )
        facts["n_rows"] = n
        if req.outcome:
            q = quote_ident(req.outcome)
            r = con.execute(f"SELECT count({q}), count(DISTINCT {q}) FROM {src}").fetchone()
            facts["outcome_non_null"], facts["outcome_distinct"] = (int(v) for v in (r or (0, 0)))
        if req.group:
            g = quote_ident(req.group)
            where = f"{g} IS NOT NULL" + (
                f" AND {quote_ident(req.outcome)} IS NOT NULL" if req.outcome else ""
            )
            sizes = con.execute(
                f"SELECT {g}, count(*) FROM {src} WHERE {where} GROUP BY 1 ORDER BY 2 LIMIT {MAX_LEVEL_SCAN + 1}"
            ).fetchall()
            facts["group_levels"] = (
                len(sizes) if len(sizes) <= MAX_LEVEL_SCAN else f">{MAX_LEVEL_SCAN}"
            )
            facts["smallest_group_n"] = int(sizes[0][1]) if sizes else 0
            facts["group_values"] = [
                as_json_scalar(s[0]) for s in sorted(sizes, key=lambda s: str(s[0]))
            ][:10]
            if req.goal == "association" and req.outcome:
                cells = con.execute(
                    f"SELECT {quote_ident(req.outcome)}, {g}, count(*) FROM {src} "
                    f"WHERE {quote_ident(req.outcome)} IS NOT NULL AND {g} IS NOT NULL GROUP BY ALL"
                ).fetchall()
                rows = {c[0] for c in cells}
                cols = {c[1] for c in cells}
                facts["table_shape"] = [len(rows), len(cols)]
                if 0 < len(rows) <= MAX_LEVEL_SCAN and 0 < len(cols) <= MAX_LEVEL_SCAN:
                    total = sum(int(c[2]) for c in cells)
                    rs = {r: sum(int(c[2]) for c in cells if c[0] == r) for r in rows}
                    cs = {k: sum(int(c[2]) for c in cells if c[1] == k) for k in cols}
                    expected = [rs[r] * cs[k] / total for r in rows for k in cols] if total else []
                    facts["min_expected_count"] = round(min(expected), 4) if expected else None
                    facts["share_expected_below_5"] = (
                        round(sum(e < 5 for e in expected) / len(expected), 4) if expected else None
                    )
        if req.goal == "predict" and req.outcome:
            vals = con.execute(
                f"SELECT DISTINCT {quote_ident(req.outcome)} FROM {src} WHERE {quote_ident(req.outcome)} IS NOT NULL LIMIT 3"
            ).fetchall()
            facts["outcome_values"] = [as_json_scalar(v[0]) for v in vals]
            if len(vals) == 2:
                cnt = con.execute(
                    f"SELECT {quote_ident(req.outcome)}, count(*) FROM {src} WHERE {quote_ident(req.outcome)} IS NOT NULL GROUP BY 1 ORDER BY 2, 1"
                ).fetchall()
                facts["minority_value"] = as_json_scalar(cnt[0][0])
    ctx.check_cancelled()
    return facts


def _scale(
    schema: DatasetSchema, name: str, declared: MeasurementScale | None = None
) -> MeasurementScale:
    return scale_of(column_schema(schema, name), declared)


def _ref(name: str, scale: MeasurementScale | None) -> dict[str, JsonValue]:
    return {"column": name, **({"scale": scale.value} if scale else {})}


def advise(
    path: Path, schema: DatasetSchema, req: AdvisorRequest, ctx: ExecutionContext
) -> AdvisorResponse:
    for name in [req.outcome, req.group, req.second, req.time_column, *req.predictors]:
        if name:
            column_schema(schema, name)
    facts = _facts(path, schema, req, ctx)
    recs: list[dict[str, Any]] = []
    notes = [
        "Recommendations come from a fixed, documented rule table applied to the declared measurement scales and the study design you described; nothing has been run.",
        "Assumption pre-tests (e.g. normality) are not used to pick the method — choosing a test from a preliminary test on the same data distorts error rates. Review the assumption diagnostics reported with the result instead.",
    ]

    def add(  # noqa: PLR0917 - rule-table helper; argument order mirrors the rule table
        method_id: str,
        title: str,
        config: dict[str, Any],
        rationale: list[str],
        check: list[str] | None = None,
        caveats: list[str] | None = None,
    ) -> None:
        recs.append(
            {
                "method_id": method_id,
                "title": title,
                "config": config,
                "rationale": rationale,
                "check": check or [],
                "caveats": caveats or [],
            }
        )

    oscale = _scale(schema, req.outcome, req.outcome_scale) if req.outcome else None
    oref = _ref(req.outcome, req.outcome_scale) if req.outcome else None
    g = req.goal

    if g == "describe":
        if not req.outcome:
            raise _missing("a variable")
        if oscale in NUMERIC:
            add(
                "desc.summary",
                "Summary statistics",
                {"variables": [oref]},
                [
                    f"'{req.outcome}' is {oscale.value}-scale: means, SDs and quantiles are meaningful."
                ],
            )
            add(
                "desc.outliers",
                "Outlier screening",
                {"variable": oref, "rule": "iqr"},
                ["Complements the summary with values to review."],
            )
        else:
            add(
                "desc.frequency",
                "Frequency table",
                {"variable": oref},
                [
                    f"'{req.outcome}' is {oscale.value if oscale else 'categorical'}: counts and percentages describe it; means would not be meaningful."
                ],
            )
        add(
            "desc.missingness",
            "Missing-data summary",
            {"columns": [req.outcome]},
            ["Shows how much of the variable is missing before interpreting any statistic."],
        )

    elif g == "compare_groups":
        if not req.outcome:
            raise _missing("an outcome")
        if not req.group:
            raise _missing("a grouping column")
        k = facts.get("group_levels")
        if not isinstance(k, int) or k > 50:
            raise EngineError(
                "advisor_too_many_groups",
                f"'{req.group}' has more than 50 groups; recode it first.",
            )
        if k < 2:
            raise EngineError(
                "advisor_one_group", f"'{req.group}' has fewer than 2 groups with data."
            )
        small = facts.get("smallest_group_n", 0) < 5
        cav = (
            [
                f"The smallest group has {facts['smallest_group_n']} observations; results will be imprecise."
            ]
            if small
            else []
        )
        groups = facts.get("group_values", [])[:2] if k == 2 else None
        if oscale in CATEGORICAL:
            add(
                "test.chi_square",
                "Chi-square test of independence",
                {"rows": {"column": req.group}, "columns": oref},
                [
                    "Both variables are categorical: compare the distribution of the outcome across groups."
                ],
                ["Expected counts (Cochran's rule)"],
            )
        elif oscale is MeasurementScale.ORDINAL:
            if k == 2:
                add(
                    "test.mann_whitney",
                    "Mann–Whitney U test",
                    {"outcome": oref, "group_column": req.group, "groups": groups},
                    [
                        "Ordinal outcome, two independent groups: a rank-based comparison does not assume equal intervals."
                    ],
                    caveats=cav,
                )
            else:
                add(
                    "test.kruskal",
                    "Kruskal–Wallis H test",
                    {"outcome": oref, "group_column": req.group},
                    [f"Ordinal outcome, {k} independent groups: rank-based."],
                    caveats=cav,
                )
        elif k == 2:
            add(
                "test.t_independent",
                "Welch's t-test",
                {
                    "outcome": oref,
                    "group_column": req.group,
                    "groups": groups,
                    "equal_variances": False,
                },
                [
                    "Numeric outcome, two independent groups → difference in means.",
                    "Welch's version is the default: it stays valid when variances differ and loses little when they are equal.",
                ],
                [
                    "Approximate normality of each group mean (Shapiro–Wilk, Q–Q)",
                    "Independence (from the design)",
                ],
                cav,
            )
            add(
                "test.mann_whitney",
                "Mann–Whitney U test",
                {"outcome": oref, "group_column": req.group, "groups": groups},
                [
                    "Alternative if the question is about stochastic superiority rather than means, or with strong outliers."
                ],
            )
            add(
                "test.permutation",
                "Permutation test (difference in means)",
                {"outcome": oref, "group_column": req.group, "groups": groups, "seed": 0},
                ["Alternative making no distributional assumption beyond exchangeability."],
            )
            add(
                "test.bootstrap_ci",
                "Bootstrap interval for the difference in means",
                {"variable": oref, "group_column": req.group, "groups": groups, "seed": 0},
                ["Interval estimate without a normality assumption."],
            )
        else:
            add(
                "test.anova_oneway",
                "Welch's one-way ANOVA",
                {
                    "outcome": oref,
                    "group_column": req.group,
                    "welch": True,
                    "post_hoc": "pairwise_welch_holm",
                },
                [
                    f"Numeric outcome, {k} independent groups → compare means.",
                    "Welch's ANOVA is robust to unequal variances; pairwise Welch tests with Holm adjustment follow.",
                ],
                ["Approximate normality of residuals", "Independence"],
                cav,
            )
            add(
                "test.anova_oneway",
                "Classic ANOVA with Tukey HSD",
                {"outcome": oref, "group_column": req.group, "welch": False, "post_hoc": "tukey"},
                [
                    "Alternative when equal variances are justified by the design or prior knowledge."
                ],
                ["Equal variances (Brown–Forsythe)"],
            )
            add(
                "test.kruskal",
                "Kruskal–Wallis H test",
                {"outcome": oref, "group_column": req.group},
                ["Rank-based alternative (e.g. strong outliers)."],
            )

    elif g == "compare_paired":
        if not req.outcome:
            raise _missing("the first measurement")
        if not req.second:
            raise _missing("the second measurement")
        sref = _ref(req.second, None)
        add(
            "test.t_paired",
            "Paired t-test",
            {"first": oref, "second": sref},
            ["Two measurements on the same units → analyse within-unit differences."],
            ["Approximate normality of the differences", "Pairs are independent of each other"],
        )
        add(
            "test.wilcoxon",
            "Wilcoxon signed-rank test",
            {"first": oref, "second": sref},
            ["Rank-based alternative for skewed differences or outliers."],
        )

    elif g == "compare_to_value":
        if not req.outcome:
            raise _missing("a variable")
        if req.value is None:
            raise EngineError("advisor_missing_role", "This goal needs the reference value.")
        add(
            "test.t_one_sample",
            "One-sample t-test",
            {"variable": oref, "mu0": req.value},
            [f"Compare the mean of '{req.outcome}' with {req.value:g}."],
            ["Approximate normality of the mean"],
        )
        add(
            "test.wilcoxon",
            "Wilcoxon signed-rank test (one sample)",
            {"first": oref, "mu0": req.value},
            ["Rank-based alternative (symmetry about the reference value)."],
        )
        add(
            "test.bootstrap_ci",
            "Bootstrap interval for the mean",
            {"variable": oref, "seed": 0},
            [
                "Interval estimate without a normality assumption; compare it with the reference value."
            ],
        )

    elif g == "relationship":
        if not req.outcome:
            raise _missing("a first variable")
        if not req.second:
            raise _missing("a second variable")
        s2 = _scale(schema, req.second)
        both_numeric = oscale in NUMERIC and s2 in NUMERIC
        vars_ = [oref, _ref(req.second, None)]
        if both_numeric:
            add(
                "corr.matrix",
                "Pearson correlation",
                {"variables": vars_, "method": "pearson", "p_adjust": "none"},
                ["Both variables are numeric: Pearson's r measures linear association."],
                ["Linearity and outliers (inspect a scatter plot)"],
            )
            add(
                "corr.matrix",
                "Spearman correlation",
                {"variables": vars_, "method": "spearman", "p_adjust": "none"},
                ["Monotonic (not necessarily linear) association; robust to outliers."],
            )
            add(
                "reg.linear",
                "Simple linear regression",
                {"outcome": oref, "predictors": [{"column": req.second}]},
                ["If one variable is an outcome: slope with interval and residual diagnostics."],
            )
        else:
            add(
                "corr.matrix",
                "Spearman correlation",
                {"variables": vars_, "method": "spearman", "p_adjust": "none"},
                ["At least one variable is ordinal: rank correlation."],
            )
            add(
                "corr.matrix",
                "Kendall's τ_b",
                {"variables": vars_, "method": "kendall", "p_adjust": "none"},
                ["Rank correlation that handles many ties well."],
            )

    elif g == "predict":
        if not req.outcome:
            raise _missing("an outcome")
        if not req.predictors:
            raise _missing("at least one predictor")
        preds = [{"column": p} for p in req.predictors]
        values = facts.get("outcome_values", [])
        col = column_schema(schema, req.outcome)
        if len(values) == 2 or col.logical_type is LogicalType.BOOLEAN:
            event = facts.get("minority_value")
            add(
                "reg.logistic",
                "Logistic regression",
                {"outcome": req.outcome, "event": event, "predictors": preds},
                [
                    f"Binary outcome ({', '.join(str(v) for v in values)}) → model the log-odds of the event."
                ],
                ["Events per term ≥ 10", "No separation", "Linearity in the log-odds"],
                [
                    f"Event prefilled as the less frequent value ({event!r}); confirm it is the outcome of interest."
                ],
            )
        elif oscale in NUMERIC and col.logical_type in NUMERIC_TYPES:
            add(
                "reg.linear",
                "Linear regression",
                {"outcome": oref, "predictors": preds},
                ["Numeric outcome → linear model of its mean."],
                [
                    "Linearity",
                    "Constant variance (Breusch–Pagan; HC3 if violated)",
                    "Residual normality",
                    "Collinearity (VIF)",
                ],
            )
        else:
            raise EngineError(
                "advisor_unsupported",
                f"No regression method for a {oscale.value if oscale else 'categorical'} outcome with more than two values yet (multinomial/ordinal models are scheduled).",
            )

    elif g == "association":
        if not req.outcome:
            raise _missing("a first categorical variable")
        if not req.group:
            raise _missing("a second categorical variable")
        shape = facts.get("table_shape", [0, 0])
        mexp = facts.get("min_expected_count")
        cfg = {"rows": {"column": req.group}, "columns": oref}
        sparse = mexp is not None and (mexp < 1 or (facts.get("share_expected_below_5") or 0) > 0.2)
        if shape == [2, 2] and sparse:
            add(
                "test.fisher_exact",
                "Fisher's exact test",
                cfg,
                [
                    f"2×2 table with small expected counts (minimum {mexp}): the exact test avoids the χ² approximation."
                ],
            )
            add(
                "test.chi_square",
                "Chi-square test",
                cfg,
                ["Shown for comparison; its approximation is doubtful here."],
            )
        else:
            add(
                "test.chi_square",
                "Chi-square test of independence",
                cfg,
                [f"{shape[0]}×{shape[1]} table of two categorical variables."],
                ["Expected counts (Cochran's rule)"],
                ["Some expected counts are small; consider combining sparse categories."]
                if sparse
                else [],
            )
            if shape == [2, 2]:
                add(
                    "test.fisher_exact",
                    "Fisher's exact test",
                    cfg,
                    [
                        "Exact alternative for a 2×2 table; also gives the odds ratio with an exact interval."
                    ],
                )
        add(
            "desc.crosstab",
            "Cross-tabulation",
            {"rows": {"column": req.group}, "columns": oref},
            ["Row/column percentages to describe the association."],
        )

    elif g in ("kpi_trend", "anomalies"):
        if not req.time_column:
            raise _missing("a date/time column")
        tcol = column_schema(schema, req.time_column)
        if tcol.logical_type not in TEMPORAL_TYPES:
            raise EngineError(
                "invalid_variable", f"'{req.time_column}' is not a date or timestamp column."
            )
        metric = (
            {"name": f"sum of {req.outcome}", "kind": "sum", "column": req.outcome}
            if req.outcome
            else {"name": "row count", "kind": "count"}
        )
        if g == "kpi_trend":
            add(
                "diag.kpi_trend",
                "KPI trend",
                {"metric": metric, "time_column": req.time_column, "grain": "month"},
                ["Metric per period with period-over-period change."],
                caveats=[
                    "Confirm the metric definition (sum vs mean vs ratio) and the period grain."
                ],
            )
            add(
                "diag.anomaly",
                "Anomaly screening",
                {"metric": metric, "time_column": req.time_column, "grain": "month"},
                ["Flags unusual periods relative to the trailing baseline."],
            )
        else:
            add(
                "diag.anomaly",
                "Anomaly screening",
                {"metric": metric, "time_column": req.time_column, "grain": "day"},
                ["Trailing robust z-score: uses past periods only."],
                ["Stable baseline (no seasonality in the window)"],
            )

    elif g == "kpi_breakdown":
        if not req.group:
            raise _missing("a dimension")
        metric = (
            {"name": f"sum of {req.outcome}", "kind": "sum", "column": req.outcome}
            if req.outcome
            else {"name": "row count", "kind": "count"}
        )
        add(
            "diag.breakdown",
            "Breakdown and Pareto",
            {"metric": metric, "dimensions": [req.group]},
            ["Segment values, shares and Pareto concentration, reconciled to the total."],
            caveats=["Confirm the metric definition."],
        )

    elif g == "missing_data":
        cols = [c for c in [req.outcome, req.group, req.second, *req.predictors] if c]
        add(
            "desc.missingness",
            "Missing-data summary",
            {"columns": cols},
            ["NULL, non-finite and blank counts, complete cases and missingness patterns."],
        )

    elif g == "outliers":
        if not req.outcome:
            raise _missing("a numeric variable")
        add(
            "desc.outliers",
            "Outlier screening (IQR)",
            {"variable": oref, "rule": "iqr"},
            ["Tukey fences are robust to the outliers themselves."],
        )
        add(
            "desc.outliers",
            "Outlier screening (modified z)",
            {"variable": oref, "rule": "modified_z"},
            ["Median/MAD based alternative."],
        )

    if not recs:
        raise EngineError(
            "advisor_no_match", "No method matches this combination of goal and variables."
        )
    out = [
        Recommendation(rank=i + 1, primary=i == 0, **{k: v for k, v in r.items()})
        for i, r in enumerate(recs)
    ]
    for r in out:
        r.config = {k: v for k, v in r.config.items() if v is not None}
    return AdvisorResponse(
        goal=req.goal, goal_title=GOALS[req.goal], facts=facts, recommendations=out, notes=notes
    )


__all__ = [
    "GOALS",
    "AdvisorGoal",
    "AdvisorRequest",
    "AdvisorResponse",
    "Recommendation",
    "advise",
    "advisor_goals",
]
