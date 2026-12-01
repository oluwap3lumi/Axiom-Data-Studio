"""Diagnostic analytics over an explicit metric (see ``metrics.py``): KPI trend with
period-over-period change, breakdown with shares and Pareto, variance decomposition between
two explicitly defined row sets, and anomaly screening.

Decompositions are checked to reconcile with the total change (exactly for additive
INTEGER/DECIMAL/count metrics, within a stated tolerance for float or ratio metrics). The
check result is part of the output. Contribution describes *where* a change occurred in
this data; it does not establish *why*.
"""

from __future__ import annotations

import datetime as dt
import math
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path
from typing import Any

from pydantic import Field, model_validator

from axiom_engine.contracts.envelope import Notice
from axiom_engine.contracts.schema import DatasetSchema, quote_ident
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
    VariableRole,
)
from axiom_engine.errors import EngineError
from axiom_engine.execution.context import ExecutionContext
from axiom_engine.nodes.rows import Op, Predicate, predicate_sql
from axiom_engine.stats import metrics as mt
from axiom_engine.stats.core import StatMethod, StrictConfig, as_json_scalar, column_schema

MAX_PERIODS = 1000
MAX_SEGMENTS = 2000
FLOAT_RTOL = 1e-9
_METRIC_ROLE = VariableRole(
    name="metric",
    description="Explicit metric definition (sum, count, distinct count, mean or ratio)",
    scales=[MeasurementScale.RATIO, MeasurementScale.INTERVAL],
)
_TIME_ROLE = VariableRole(
    name="time_column",
    description="Date or timestamp column defining periods",
    scales=[MeasurementScale.INTERVAL],
)
_DIM_ROLE = VariableRole(
    name="dimension",
    description="Categorical column(s) to break the metric down by",
    scales=[MeasurementScale.NOMINAL, MeasurementScale.ORDINAL, MeasurementScale.BINARY],
    max_count=2,
)
NOT_CAUSAL = (
    "Changes, shares and contributions describe where differences occur in this data; they "
    "do not establish causes."
)
KITAGAWA = Reference(
    citation="Kitagawa, E. M. (1955). Components of a difference between two rates. JASA "
    "50(272), 1168–1194.",
    url="https://doi.org/10.1080/01621459.1955.10501299",
)
HAMPEL = Reference(
    citation="Hampel, F. R. (1974). The influence curve and its role in robust estimation. "
    "JASA 69(346), 383–393.",
    url="https://doi.org/10.1080/01621459.1974.10482962",
)


# --- helpers ---------------------------------------------------------------------------
def _add_period(d: dt.date, grain: mt.Grain) -> dt.date:
    if grain == "day":
        return d + dt.timedelta(days=1)
    if grain == "week":
        return d + dt.timedelta(days=7)
    months = {"month": 1, "quarter": 3, "year": 12}[grain]
    m = d.month - 1 + months
    return dt.date(d.year + m // 12, m % 12 + 1, 1)


def _range_where(schema: DatasetSchema, col: str, start: str | None, end: str | None) -> str:
    parts = [f"{quote_ident(col)} IS NOT NULL"]
    if start:
        parts.append(predicate_sql(schema, Predicate(column=col, op=Op.GTE, value=start), 0))
    if end:
        parts.append(predicate_sql(schema, Predicate(column=col, op=Op.LT, value=end), 0))
    return " AND ".join(parts)


def _where(schema: DatasetSchema, preds: list[Predicate]) -> str:
    return " AND ".join(f"({predicate_sql(schema, p, i)})" for i, p in enumerate(preds)) or "TRUE"


def _count(con: Any, path: Path, where: str) -> int:
    row = con.execute(f"SELECT count(*) FROM {mt.source(path)} WHERE {where}").fetchone()
    return int(row[0]) if row else 0


def _change(
    m: mt.MetricSpec, new: Any, old: Any
) -> tuple[Any, float | None, float | None, str | None]:
    """(absolute change, % change, percentage-point change, reason for undefined %)."""
    if new is None or old is None:
        return None, None, None, "value undefined in one of the periods"
    diff = mt.sub(new, old)
    pct, why = mt.pct_change(float(new), float(old))
    pp = 100.0 * (float(new) - float(old)) if m.proportion else None
    return diff, pct, pp, why


def _reconcile(total: Any, parts: list[Any], exact: bool) -> tuple[Any, bool, float]:
    """(residual, reconciled, tolerance)."""
    if exact and all(isinstance(p, Decimal) for p in parts) and isinstance(total, Decimal):
        exact_residual = total - sum(parts, Decimal(0))
        return exact_residual, exact_residual == 0, 0.0
    s = math.fsum(float(p) for p in parts)
    tol = FLOAT_RTOL * max(1.0, abs(float(total)), *(abs(float(p)) for p in parts))
    residual = float(total) - s
    return residual, abs(residual) <= tol, tol


def _check(name: str, residual: Any, ok: bool, tol: float) -> AssumptionCheck:
    return AssumptionCheck(
        assumption_id="reconciliation",
        method=f"{name}: sum of parts vs total"
        + (" (exact decimal arithmetic)" if tol == 0 else f" (tolerance {tol:.3g})"),
        statistic=float(residual),
        finding="no_evidence_against" if ok else "violated",
        note="The parts add up to the total."
        if ok
        else "The parts do not add up to the total; see the reconciliation table.",
    )


class _MetricConfig(StrictConfig):
    metric: mt.MetricSpec


class _TimeConfig(_MetricConfig):
    time_column: str
    grain: mt.Grain = "month"
    start: str | None = Field(None, description="Inclusive ISO date/time")
    end: str | None = Field(None, description="Exclusive ISO date/time")


def _series(
    con: Any, path: Path, schema: DatasetSchema, config: _TimeConfig
) -> tuple[list[dict[str, Any]], int, dt.date | None]:
    """Complete period series (gaps filled with explicit empty periods), rows with NULL
    time, latest observed date."""
    col = column_schema(schema, config.time_column)
    bucket = mt.time_bucket(col, config.grain)
    where = _range_where(schema, col.name, config.start, config.end)
    rows = mt.aggregate(con, path, schema, config.metric, [("period", bucket)], extra_where=where)
    null_time = _count(
        con,
        path,
        f"({mt.filters_sql(schema, config.metric.filters)}) AND {quote_ident(col.name)} IS NULL",
    )
    latest_row = con.execute(
        f"SELECT CAST(max({quote_ident(col.name)}) AS DATE) FROM {mt.source(path)} WHERE {where}"
    ).fetchone()
    latest = latest_row[0] if latest_row else None
    by_period = {r[0]: r for r in rows}
    if not by_period:
        return [], null_time, latest
    first, last = min(by_period), max(by_period)
    out: list[dict[str, Any]] = []
    d = first
    while d <= last:
        if len(out) >= MAX_PERIODS:
            raise EngineError(
                "too_many_periods",
                f"More than {MAX_PERIODS} periods; use a coarser grain or a narrower range.",
            )
        r = by_period.get(d)
        n_rows = int(r[1]) if r else 0
        if r is None:
            num = den = val = None
            why: str | None = "no rows in this period"
        else:
            num, den, val, why = mt.values_of(config.metric, n_rows, r[2], r[3])
        out.append(
            {"period": d, "n_rows": n_rows, "num": num, "den": den, "value": val, "why": why}
        )
        d = _add_period(d, config.grain)
    return out, null_time, latest


# --- diag.kpi_trend ---------------------------------------------------------------------
class TrendConfig(_TimeConfig):
    pass


class TrendMethod(StatMethod):
    id = "diag.kpi_trend"
    family = "diagnostic"
    title = "KPI trend and period-over-period change"
    purpose = (
        "A metric per period (day/week/month/quarter/year) with absolute, percentage and "
        "percentage-point change from the previous period."
    )
    roles = (_METRIC_ROLE, _TIME_ROLE)
    config_model = TrendConfig
    sample_requirements = "At least one row with a time value."
    missing_policy = (
        "Rows with a NULL time value are excluded and counted. Periods without rows are shown "
        "explicitly with an undefined value (not 0)."
    )
    computation = "Exact SQL aggregation; at most 1,000 periods."
    outputs = ("per-period numerator, denominator, value, change, % change, pp change",)
    interpretation_rules = (
        "Percentage change is undefined when the previous value is 0.",
        "Changes in rates/proportions are also given in percentage points; a change from 10% "
        "to 12% is +2 pp and +20%.",
        NOT_CAUSAL,
    )
    limitations = (
        "Weeks are ISO weeks (Monday start); timestamp-with-time-zone columns use UTC periods.",
        "The latest period may be incomplete; this is flagged when it can be detected.",
        "No seasonal adjustment.",
    )

    def validate(self, schema: DatasetSchema, config: TrendConfig) -> list[Notice]:
        mt.validate_metric(schema, config.metric)
        mt.time_bucket(column_schema(schema, config.time_column), config.grain)
        _range_where(schema, config.time_column, config.start, config.end)
        return []

    def execute(
        self, path: Path, schema: DatasetSchema, config: TrendConfig, ctx: ExecutionContext
    ) -> StatisticalResult:
        m = config.metric
        with ctx.connect() as con:
            n_rows = mt.row_count(con, path)
            series, null_time, latest = _series(con, path, schema, config)
        ctx.check_cancelled()
        rows: list[list[Any]] = []
        prev: dict[str, Any] | None = None
        diff: Any
        pct: float | None
        pp: float | None
        why: str | None
        for p in series:
            diff, pct, pp, why = (
                (None, None, None, "first period")
                if prev is None
                else _change(m, p["value"], prev["value"])
            )
            rows.append(
                [
                    p["period"].isoformat(),
                    p["n_rows"],
                    mt.out(p["num"]),
                    mt.out(p["den"]),
                    mt.out(p["value"]),
                    mt.out(diff),
                    pct,
                    pp,
                    p["why"] or (why if pct is None else None),
                ]
            )
            prev = p
        interp = [NOT_CAUSAL]
        incomplete = False
        if series and latest is not None and config.end is None:
            nxt = _add_period(series[-1]["period"], config.grain)
            incomplete = latest < nxt - dt.timedelta(days=1)
            if incomplete:
                interp.insert(
                    0,
                    f"The latest period ({series[-1]['period'].isoformat()}) has data only "
                    f"through {latest.isoformat()} and may be incomplete.",
                )
        if len(rows) >= 2 and rows[-1][6] is not None:
            interp.insert(
                0,
                f"{m.name}: {rows[-1][4]} in {rows[-1][0]} vs {rows[-2][4]} in {rows[-2][0]} "
                f"({rows[-1][6]:+.1f}%"
                + (f", {rows[-1][7]:+.2f} pp" if rows[-1][7] is not None else "")
                + ").",
            )
        used = sum(p["n_rows"] for p in series)
        unit = mt.metric_unit(schema, m)
        return StatisticalResult(
            analysis_kind=self.id,
            variables={"time_column": [config.time_column]},
            sample=SampleAccounting(
                n_rows=n_rows,
                n_used=used,
                exclusions=[Exclusion(reason="time value is NULL", count=null_time)]
                if null_time
                else [],
                missing_policy=self.missing_policy,
            ),
            tables=[
                ResultTable(
                    name="trend",
                    columns=[
                        "period",
                        "n_rows",
                        "numerator",
                        "denominator",
                        "value",
                        "change",
                        "pct_change",
                        "pp_change",
                        "note",
                    ],
                    rows=rows,
                    note=f"Metric '{m.name}' ({m.kind}{', unit ' + unit if unit else ''}); "
                    f"{config.grain} periods; change vs previous period.",
                )
            ],
            interpretation=interp,
            charts={
                "line": {
                    "x": [r[0] for r in rows],
                    "y": [r[4] for r in rows],
                    "unit": unit,
                    "incomplete_last": incomplete,
                }
            },
        )


# --- diag.breakdown ---------------------------------------------------------------------
class BreakdownConfig(_MetricConfig):
    dimensions: list[str] = Field(min_length=1, max_length=2)
    top_n: int = Field(50, ge=1, le=500)
    pareto_threshold: float = Field(0.8, gt=0, lt=1)


class BreakdownMethod(StatMethod):
    id = "diag.breakdown"
    family = "diagnostic"
    title = "Breakdown, shares and Pareto"
    purpose = (
        "A metric by one or two dimensions with each segment's share of the total, Pareto "
        "concentration and a reconciliation of segments to the total. Drill down by adding a "
        "segment as a metric filter."
    )
    roles = (_METRIC_ROLE, _DIM_ROLE)
    config_model = BreakdownConfig
    sample_requirements = "Any number of rows."
    missing_policy = "NULL dimension values form their own segment so segments reconcile."
    computation = (
        "Exact SQL aggregation; the top segments are listed and the rest combined into "
        "'other' (still reconciled)."
    )
    outputs = ("segment values, shares, cumulative share (Pareto), reconciliation",)
    interpretation_rules = (
        "Shares are defined for additive metrics; for ratios the shares of numerator and "
        "denominator are shown instead. Distinct counts are not additive across segments.",
        "Pareto concentration is computed only when all segment values are non-negative.",
        NOT_CAUSAL,
    )
    limitations = (f"At most {MAX_SEGMENTS} segments.",)

    def validate(self, schema: DatasetSchema, config: BreakdownConfig) -> list[Notice]:
        mt.validate_metric(schema, config.metric)
        for d in config.dimensions:
            column_schema(schema, d)
        return []

    def execute(
        self, path: Path, schema: DatasetSchema, config: BreakdownConfig, ctx: ExecutionContext
    ) -> StatisticalResult:
        m = config.metric
        keys = [(f"k{i}", quote_ident(d)) for i, d in enumerate(config.dimensions)]
        nk = len(keys)
        with ctx.connect() as con:
            n_rows = mt.row_count(con, path)
            seg_rows = mt.aggregate(con, path, schema, m, keys)
            total_row = mt.aggregate(con, path, schema, m, [])[0]
        ctx.check_cancelled()
        if len(seg_rows) > MAX_SEGMENTS:
            raise EngineError(
                "too_many_segments", f"{len(seg_rows):,} segments exceed {MAX_SEGMENTS}."
            )
        t_num, t_den, t_val, t_why = mt.values_of(m, int(total_row[0]), total_row[1], total_row[2])
        segs: list[_Seg] = []
        for r in seg_rows:
            num, den, val, why = mt.values_of(m, int(r[nk]), r[nk + 1], r[nk + 2])
            segs.append(_Seg(tuple(r[:nk]), int(r[nk]), num, den, val, why))
        segs.sort(
            key=lambda s: (s.val is None, -(float(s.val) if s.val is not None else 0), str(s.key))
        )
        shown, rest = segs[: config.top_n], segs[config.top_n :]
        if rest:
            r_num = _sum([s.num for s in rest])
            r_den = _sum([s.den for s in rest]) if m.is_ratio else None
            r_val = (
                mt.ratio(r_num, r_den)
                if m.is_ratio
                else (None if m.kind == "count_distinct" else r_num)
            )
            shown.append(
                _Seg(
                    (f"(other: {len(rest)} segments)",) + ("",) * (nk - 1),
                    sum(s.n for s in rest),
                    r_num,
                    r_den,
                    r_val,
                    "distinct counts cannot be combined" if m.kind == "count_distinct" else None,
                )
            )
        nonneg = all(s.val is not None and float(s.val) >= 0 for s in segs)
        cum = 0.0
        reach = None
        out_rows = []
        for i, s in enumerate(shown):
            share = share_num = share_den = None
            if m.additive and t_val is not None and t_val != 0 and s.val is not None:
                share = float(s.val) / float(t_val)
            if m.is_ratio:
                share_num = mt.ratio(s.num, t_num)
                share_den = mt.ratio(s.den, t_den)
            cum_share = None
            if share is not None and nonneg:
                cum += share
                cum_share = cum
                if reach is None and cum >= config.pareto_threshold - 1e-12:
                    reach = i + 1
            out_rows.append(
                [
                    *[as_json_scalar(k) for k in s.key],
                    s.n,
                    mt.out(s.num),
                    mt.out(s.den),
                    mt.out(s.val),
                    share,
                    cum_share,
                    share_num,
                    share_den,
                    s.why,
                ]
            )
        checks = []
        recon_rows = []
        if m.kind != "count_distinct":
            parts = [
                (
                    "numerator",
                    t_num,
                    _filled([s.num for s in segs], t_num),
                )
            ]
            if m.is_ratio:
                parts.append(
                    (
                        "denominator",
                        t_den,
                        _filled([s.den for s in segs], t_den),
                    )
                )
            for label, total, values in parts:
                if total is None:
                    continue
                residual, ok, tol = _reconcile(total, values, exact=True)
                recon_rows.append(
                    [
                        label,
                        mt.out(total),
                        mt.out(_sum(values)),
                        mt.out(residual) if isinstance(residual, Decimal) else residual,
                        tol,
                        ok,
                    ]
                )
                checks.append(_check(f"segments {label}", residual, ok, tol))
        interp = [NOT_CAUSAL]
        if reach is not None:
            interp.insert(
                0,
                f"{reach} of {len(segs)} segments account for at least "
                f"{config.pareto_threshold:.0%} of {m.name}.",
            )
        elif m.additive and not nonneg:
            interp.insert(
                0,
                "Pareto concentration is not shown because some segment values are negative "
                "or undefined.",
            )
        if m.kind == "count_distinct":
            interp.insert(
                0,
                "Distinct counts are not additive: segment counts can sum to more than the total.",
            )
        unit = mt.metric_unit(schema, m)
        return StatisticalResult(
            analysis_kind=self.id,
            variables={"dimensions": list(config.dimensions)},
            sample=SampleAccounting(
                n_rows=n_rows,
                n_used=int(total_row[0]),
                missing_policy=self.missing_policy,
            ),
            estimates=[
                Estimate(
                    name=f"total {m.name}",
                    value=None if t_val is None else float(t_val),
                    unit=unit,
                    undefined_reason=t_why,
                )
            ],
            tables=[
                ResultTable(
                    name="segments",
                    columns=[
                        *config.dimensions,
                        "n_rows",
                        "numerator",
                        "denominator",
                        "value",
                        "share",
                        "cumulative_share",
                        "share_of_numerator",
                        "share_of_denominator",
                        "note",
                    ],
                    rows=out_rows,
                    truncated=bool(rest),
                    note=f"Sorted by value (descending). Total {m.name} = {mt.out(t_val)}"
                    + (f" {unit}" if unit else "")
                    + ".",
                ),
                ResultTable(
                    name="reconciliation",
                    columns=[
                        "quantity",
                        "total",
                        "sum_of_segments",
                        "residual",
                        "tolerance",
                        "reconciled",
                    ],
                    rows=recon_rows,
                ),
            ],
            assumption_checks=checks,
            interpretation=interp,
            charts={
                "bars": [
                    {"label": " / ".join(str(k) for k in r[:nk]), "value": r[nk + 3]}
                    for r in out_rows[:50]
                ]
            },
        )


@dataclass
class _Seg:
    key: tuple[Any, ...]
    n: int
    num: Any
    den: Any
    val: Any
    why: str | None


def _filled(values: list[Any], total: Any) -> list[Any]:
    """Undefined segment parts as zero of the total's type (for reconciliation sums)."""
    zero: Any = Decimal(0) if isinstance(total, Decimal) else 0.0
    return [zero if v is None else v for v in values]


def _sum(values: list[Any]) -> Any:
    vals = [v for v in values if v is not None]
    if not vals:
        return None
    if all(isinstance(v, Decimal) for v in vals):
        return sum(vals, Decimal(0))
    return math.fsum(float(v) for v in vals)


# --- diag.variance ----------------------------------------------------------------------
class VarianceConfig(_MetricConfig):
    dimension: str
    baseline: list[Predicate] = Field(min_length=1, max_length=20)
    comparison: list[Predicate] = Field(min_length=1, max_length=20)
    baseline_label: str = Field("baseline", max_length=40)
    comparison_label: str = Field("comparison", max_length=40)

    @model_validator(mode="after")
    def _distinct(self) -> VarianceConfig:
        if self.baseline == self.comparison:
            raise ValueError("baseline and comparison must differ")
        return self


class VarianceMethod(StatMethod):
    id = "diag.variance"
    family = "diagnostic"
    title = "Variance and contribution analysis"
    purpose = (
        "Decomposes the change in a metric between two explicitly defined row sets (e.g. two "
        "periods) into segment contributions: additive differences, or rate and mix effects "
        "for ratio metrics."
    )
    roles = (_METRIC_ROLE, _DIM_ROLE)
    config_model = VarianceConfig
    assumptions = (
        Assumption(
            id="reconciliation",
            statement="Segment contributions must add up to the total change.",
            assessable=True,
            diagnostic="Checked exactly (decimal) or within 1e-9 relative (float/ratio).",
        ),
    )
    sample_requirements = "Rows in both the baseline and the comparison set."
    missing_policy = (
        "NULL dimension values form their own segment. For additive metrics a segment absent "
        "from one set contributes its full value (absent = 0)."
    )
    computation = "Exact SQL aggregation per set and segment."
    outputs = ("totals and change, per-segment contribution or rate/mix effects, reconciliation",)
    interpretation_rules = (
        "Additive metrics: contribution = comparison − baseline per segment.",
        "Ratio metrics: symmetric (Kitagawa/midpoint) decomposition into a rate effect "
        "(Δ segment ratio × average weight) and a mix effect (Δ segment weight × average "
        "ratio); there is no residual interaction term. A segment present in only one set "
        "has its ratio carried over, so its effect is entirely mix.",
        NOT_CAUSAL,
    )
    limitations = (
        "Distinct counts cannot be decomposed additively and are refused.",
        "Rows matching both sets are counted in both (reported).",
    )
    references = (KITAGAWA,)

    def validate(self, schema: DatasetSchema, config: VarianceConfig) -> list[Notice]:
        mt.validate_metric(schema, config.metric)
        column_schema(schema, config.dimension)
        _where(schema, config.baseline)
        _where(schema, config.comparison)
        if config.metric.kind == "count_distinct":
            raise EngineError(
                "non_additive_metric",
                "Distinct counts are not additive across segments; a contribution analysis "
                "would not reconcile. Use a count or sum metric.",
            )
        return []

    def execute(
        self, path: Path, schema: DatasetSchema, config: VarianceConfig, ctx: ExecutionContext
    ) -> StatisticalResult:
        m = config.metric
        w0, w1 = _where(schema, config.baseline), _where(schema, config.comparison)
        key = [("k", quote_ident(config.dimension))]
        with ctx.connect() as con:
            n_rows = mt.row_count(con, path)
            seg0 = {r[0]: r[1:] for r in mt.aggregate(con, path, schema, m, key, extra_where=w0)}
            seg1 = {r[0]: r[1:] for r in mt.aggregate(con, path, schema, m, key, extra_where=w1)}
            tot0 = mt.aggregate(con, path, schema, m, [], extra_where=w0)[0]
            tot1 = mt.aggregate(con, path, schema, m, [], extra_where=w1)[0]
            overlap = _count(con, path, f"({w0}) AND ({w1})")
            used = _count(con, path, f"({w0}) OR ({w1})")
        ctx.check_cancelled()
        n0, d0, v0, why0 = mt.values_of(m, int(tot0[0]), tot0[1], tot0[2])
        n1, d1, v1, why1 = mt.values_of(m, int(tot1[0]), tot1[1], tot1[2])
        if v0 is None or v1 is None:
            raise EngineError(
                "undefined_metric",
                f"The metric is undefined in the {'baseline' if v0 is None else 'comparison'} "
                f"set ({why0 or why1}); nothing to decompose.",
            )
        total_change, pct, pp, pct_why = _change(m, v1, v0)
        keys = sorted(set(seg0) | set(seg1), key=lambda k: (k is None, str(k)))
        if len(keys) > MAX_SEGMENTS:
            raise EngineError("too_many_segments", f"{len(keys):,} segments exceed {MAX_SEGMENTS}.")
        zero: Any = Decimal(0) if isinstance(n0, Decimal) and isinstance(n1, Decimal) else 0.0
        rows: list[list[Any]] = []
        contributions: list[Any] = []
        mix_total = rate_total = 0.0
        for k in keys:
            a, b = seg0.get(k), seg1.get(k)
            _, ad, av, _ = mt.values_of(m, int(a[0]), a[1], a[2]) if a else (None, None, None, None)
            _, bd, bv, _ = mt.values_of(m, int(b[0]), b[1], b[2]) if b else (None, None, None, None)
            if m.additive:
                base = av if av is not None else zero
                comp = bv if bv is not None else zero
                contrib = mt.sub(comp, base)
                contributions.append(contrib)
                share = (
                    float(contrib) / float(total_change)
                    if total_change not in (None, 0) and contrib is not None
                    else None
                )
                rows.append(
                    [as_json_scalar(k), mt.out(av), mt.out(bv), mt.out(contrib), share, None, None]
                )
            else:
                wa = float(ad) / float(d0) if ad and d0 else 0.0
                wb = float(bd) / float(d1) if bd and d1 else 0.0
                if av is None and bv is None:
                    continue
                # a segment present in one set only keeps its ratio (its effect is all mix)
                ra = float(av) if av is not None else float(bv)  # type: ignore[arg-type]
                rb = float(bv) if bv is not None else ra
                mix = (wb - wa) * (ra + rb) / 2
                rate = (rb - ra) * (wa + wb) / 2
                mix_total += mix
                rate_total += rate
                contributions.append(mix + rate)
                share = (
                    (mix + rate) / float(total_change) if total_change not in (None, 0) else None
                )
                rows.append(
                    [
                        as_json_scalar(k),
                        mt.out(av),
                        mt.out(bv),
                        mix + rate,
                        share,
                        rate,
                        mix,
                        wa,
                        wb,
                    ]
                )
        residual, ok, tol = _reconcile(total_change, contributions, exact=m.additive)
        unit = mt.metric_unit(schema, m)
        columns = [
            config.dimension,
            f"{config.baseline_label}_value",
            f"{config.comparison_label}_value",
            "contribution",
            "share_of_change",
            "rate_effect",
            "mix_effect",
        ]
        if not m.additive:
            columns += [f"{config.baseline_label}_weight", f"{config.comparison_label}_weight"]
        ordered = sorted(rows, key=lambda r: -abs(float(r[3])) if r[3] is not None else 0)
        interp = []
        pos = [r for r in ordered if r[3] is not None and float(r[3]) > 0]
        neg = [r for r in ordered if r[3] is not None and float(r[3]) < 0]
        interp.append(
            f"{m.name} changed from {mt.out(v0)} ({config.baseline_label}) to {mt.out(v1)} "
            f"({config.comparison_label}): {mt.out(total_change)}"
            + (f" {unit}" if unit and not m.is_ratio else "")
            + (f" ({pct:+.1f}%)" if pct is not None else f" (% change undefined: {pct_why})")
            + (f", {pp:+.2f} pp" if pp is not None else "")
            + "."
        )
        if pos:
            interp.append(f"Largest positive contribution: {pos[0][0]} ({pos[0][3]}).")
        if neg:
            interp.append(f"Largest negative contribution: {neg[0][0]} ({neg[0][3]}).")
        if not m.additive:
            interp.append(
                f"Rate effect {rate_total:+.6g}, mix effect {mix_total:+.6g} "
                f"(sum {rate_total + mix_total:+.6g})."
            )
        interp.append(NOT_CAUSAL)
        if overlap:
            interp.insert(
                0,
                f"{overlap} rows match both the baseline and the comparison definitions and "
                "are counted in both.",
            )
        return StatisticalResult(
            analysis_kind=self.id,
            variables={"dimension": [config.dimension]},
            sample=SampleAccounting(n_rows=n_rows, n_used=used, missing_policy=self.missing_policy),
            estimates=[
                Estimate(name=f"{m.name} ({config.baseline_label})", value=float(v0), unit=unit),
                Estimate(name=f"{m.name} ({config.comparison_label})", value=float(v1), unit=unit),
                Estimate(
                    name="change",
                    value=float(total_change) if total_change is not None else None,
                    unit=unit,
                ),
            ],
            tables=[
                ResultTable(
                    name="totals",
                    columns=["set", "n_rows", "numerator", "denominator", "value"],
                    rows=[
                        [config.baseline_label, int(tot0[0]), mt.out(n0), mt.out(d0), mt.out(v0)],
                        [config.comparison_label, int(tot1[0]), mt.out(n1), mt.out(d1), mt.out(v1)],
                        ["change", None, None, None, mt.out(total_change)],
                    ],
                    note=(
                        f"% change {pct:+.4f}%"
                        if pct is not None
                        else f"% change undefined: {pct_why}"
                    )
                    + (f"; {pp:+.4f} percentage points" if pp is not None else ""),
                ),
                ResultTable(
                    name="contributions",
                    columns=columns,
                    rows=ordered,
                    note="Sorted by absolute contribution. "
                    + (
                        "contribution = comparison − baseline (absent segment = 0)."
                        if m.additive
                        else "contribution = rate effect + mix effect (symmetric decomposition)."
                    ),
                ),
                ResultTable(
                    name="reconciliation",
                    columns=[
                        "total_change",
                        "sum_of_contributions",
                        "residual",
                        "tolerance",
                        "reconciled",
                    ],
                    rows=[
                        [
                            mt.out(total_change),
                            mt.out(_sum(contributions)),
                            mt.out(residual) if isinstance(residual, Decimal) else residual,
                            tol,
                            ok,
                        ]
                    ],
                ),
            ],
            assumption_checks=[_check("contributions", residual, ok, tol)],
            interpretation=interp,
            charts={
                "waterfall": {
                    "start": mt.out(v0),
                    "end": mt.out(v1),
                    "steps": [{"label": str(r[0]), "value": r[3]} for r in ordered[:30]],
                }
            },
        )


# --- diag.anomaly -----------------------------------------------------------------------
class AnomalyConfig(_TimeConfig):
    window: int = Field(8, ge=3, le=60, description="Trailing periods used as the baseline")
    threshold: float = Field(3.5, gt=0, description="|robust z| above which a period is flagged")


class AnomalyMethod(StatMethod):
    id = "diag.anomaly"
    family = "diagnostic"
    title = "Anomaly screening (trailing robust z)"
    purpose = (
        "Flags periods whose metric value departs from the median of the preceding periods by "
        "more than a threshold in robust (MAD-based) standard units. Uses only past periods."
    )
    roles = (_METRIC_ROLE, _TIME_ROLE)
    config_model = AnomalyConfig
    assumptions = (
        Assumption(
            id="stable_baseline",
            statement="The trailing window is a reasonable baseline: no trend or seasonality "
            "within it. Seasonal series produce false flags.",
            assessable=False,
        ),
    )
    sample_requirements = (
        "More periods than the window; the first `window` periods are not assessed."
    )
    missing_policy = (
        "Periods with an undefined value are not assessed and are excluded from baselines."
    )
    computation = "O(periods × window)."
    outputs = ("per-period baseline median, robust scale, score, flag",)
    interpretation_rules = (
        "A flag marks a period for investigation; it is not evidence of a cause or an error.",
        "score = (value − median) / scale, scale = 1.4826·MAD, or 1.2533·mean absolute "
        "deviation when MAD = 0 (Iglewicz & Hoaglin). If both are 0 any departure is flagged "
        "with an undefined score.",
    )
    limitations = (
        "No seasonality model; consider a longer window aligned to the season, or a grain "
        "that removes it.",
    )
    references = (
        HAMPEL,
        Reference(
            citation="Iglewicz, B. & Hoaglin, D. C. (1993). How to Detect and Handle Outliers."
        ),
    )

    def validate(self, schema: DatasetSchema, config: AnomalyConfig) -> list[Notice]:
        mt.validate_metric(schema, config.metric)
        mt.time_bucket(column_schema(schema, config.time_column), config.grain)
        return []

    def execute(
        self, path: Path, schema: DatasetSchema, config: AnomalyConfig, ctx: ExecutionContext
    ) -> StatisticalResult:
        import numpy as np  # noqa: PLC0415

        with ctx.connect() as con:
            n_rows = mt.row_count(con, path)
            series, null_time, _ = _series(con, path, schema, config)
        ctx.check_cancelled()
        history: list[float] = []
        rows = []
        flagged = 0
        assessed = 0
        for p in series:
            val = None if p["value"] is None else float(p["value"])
            if val is None:
                rows.append([p["period"].isoformat(), None, None, None, None, None, None, p["why"]])
                continue
            if len(history) < config.window:
                rows.append(
                    [
                        p["period"].isoformat(),
                        mt.out(p["value"]),
                        None,
                        None,
                        None,
                        None,
                        None,
                        "not assessed: insufficient history",
                    ]
                )
                history.append(val)
                continue
            win = np.array(history[-config.window :])
            med = float(np.median(win))
            mad = float(np.median(np.abs(win - med)))
            scale = 1.4826 * mad
            note = None
            if scale == 0:
                mean_ad = float(np.mean(np.abs(win - np.mean(win))))
                scale = 1.2533 * mean_ad
                note = "MAD = 0; mean absolute deviation used"
            if scale == 0:
                score = None
                flag = val != med
                note = "baseline is constant" + ("; value departs from it" if flag else "")
            else:
                score = (val - med) / scale
                flag = abs(score) > config.threshold
            assessed += 1
            flagged += int(flag)
            side = None if not flag else ("above" if val > med else "below")
            rows.append(
                [p["period"].isoformat(), mt.out(p["value"]), med, scale, score, flag, side, note]
            )
            history.append(val)
        interp = [
            f"{flagged} of {assessed} assessed periods are flagged "
            f"(|robust z| > {config.threshold}, "
            f"trailing {config.window}-period baseline). Flags are prompts for investigation, not "
            "explanations."
        ]
        if assessed == 0:
            interp = [
                f"No period could be assessed: more than {config.window} periods with a "
                "defined value are needed."
            ]
        return StatisticalResult(
            analysis_kind=self.id,
            variables={"time_column": [config.time_column]},
            sample=SampleAccounting(
                n_rows=n_rows,
                n_used=sum(p["n_rows"] for p in series),
                exclusions=[Exclusion(reason="time value is NULL", count=null_time)]
                if null_time
                else [],
                missing_policy=self.missing_policy,
            ),
            tables=[
                ResultTable(
                    name="anomalies",
                    columns=[
                        "period",
                        "value",
                        "baseline_median",
                        "scale",
                        "score",
                        "flagged",
                        "side",
                        "note",
                    ],
                    rows=rows,
                    note=f"Metric '{config.metric.name}', {config.grain} periods.",
                )
            ],
            interpretation=interp,
            charts={
                "line": {
                    "x": [r[0] for r in rows],
                    "y": [r[1] for r in rows],
                    "flagged": [bool(r[5]) for r in rows],
                }
            },
        )


__all__ = ["AnomalyMethod", "BreakdownMethod", "TrendMethod", "VarianceMethod"]
