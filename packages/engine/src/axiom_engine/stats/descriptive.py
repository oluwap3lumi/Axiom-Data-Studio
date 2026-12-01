"""Descriptive statistics: summary (grouped/weighted), outliers (frame methods) and the
SQL-based categorical methods live in ``categorical.py``.

Every value is computed from the snapshot; undefined values are ``None`` with a reason in
the ``undefined`` table. Nothing is sampled: inputs above ``MAX_ROWS`` are refused.
"""

from __future__ import annotations

import math
from typing import Any, Literal

import numpy as np
from pydantic import Field, model_validator

from axiom_engine.contracts.envelope import Notice
from axiom_engine.contracts.schema import DatasetSchema, LogicalType
from axiom_engine.contracts.stats import (
    Assumption,
    Estimate,
    Exclusion,
    MeasurementScale,
    Reference,
    ResultTable,
    SampleAccounting,
    StatisticalResult,
    VariableRef,
    VariableRole,
)
from axiom_engine.errors import EngineError
from axiom_engine.execution.context import ExecutionContext
from axiom_engine.stats import numeric as num
from axiom_engine.stats.core import (
    Column,
    Frame,
    FrameMethod,
    StrictConfig,
    as_json_scalar,
    column_schema,
    finite_or_none,
    require_numeric,
    scale_of,
)

MAX_VARIABLES = 50
MAX_GROUP_COLUMNS = 3
MAX_GROUPS = 500
MAX_HIST_BINS = 60
MAX_FLAGGED_ROWS = 200
GROUPABLE = frozenset(
    {
        LogicalType.STRING,
        LogicalType.INTEGER,
        LogicalType.BOOLEAN,
        LogicalType.DATE,
        LogicalType.TIMESTAMP,
        LogicalType.TIMESTAMP_TZ,
    }
)
NUMERIC_SCALES = (MeasurementScale.INTERVAL, MeasurementScale.RATIO)

HF1996 = Reference(
    citation="Hyndman, R. J. & Fan, Y. (1996). Sample quantiles in statistical packages. "
    "The American Statistician 50(4), 361–365.",
    url="https://doi.org/10.1080/00031305.1996.10473566",
)
JOANES = Reference(
    citation="Joanes, D. N. & Gill, C. A. (1998). Comparing measures of sample skewness and "
    "kurtosis. JRSS D 47(1), 183–189.",
    url="https://doi.org/10.1111/1467-9884.00122",
)
CGL = Reference(
    citation="Chan, T. F., Golub, G. H. & LeVeque, R. J. (1983). Algorithms for computing the "
    "sample variance. The American Statistician 37(3), 242–247.",
    url="https://doi.org/10.1080/00031305.1983.10483115",
)
NIST_STRD = Reference(
    citation="NIST Statistical Reference Datasets (univariate summary statistics).",
    url="https://www.itl.nist.gov/div898/strd/univ/homepage.html",
)


# --- shared helpers ------------------------------------------------------------------
def _unit(col: Column, power: int = 1) -> str | None:
    u = col.schema.unit
    if not u:
        return None
    return u if power == 1 else f"{u}²"


def _validate_weight(schema: DatasetSchema, name: str | None) -> None:
    if name is not None:
        require_numeric(schema, name)


def _weights(
    frame: Frame, name: str | None, weight_type: num.WeightType
) -> tuple[Any | None, list[Exclusion]]:
    """Weight vector (None = unweighted) and rows excluded because of the weight."""
    if name is None:
        return None, []
    col = frame[name]
    w = col.values
    valid = col.valid
    if np.any(valid & (w < 0)):
        raise EngineError(
            "invalid_weight",
            f"Weight column '{name}' has negative values; weights must be ≥ 0.",
            {"column": name},
        )
    if weight_type == "frequency" and np.any(valid & (w != np.floor(w))):
        raise EngineError(
            "invalid_weight",
            f"Frequency weights in '{name}' must be whole numbers (replication counts). "
            "Use analytic weights for relative precision weights.",
            {"column": name},
        )
    excl = []
    if int(np.sum(col.null)):
        excl.append(Exclusion(reason=f"weight '{name}' is NULL", count=int(np.sum(col.null))))
    if int(np.sum(col.nonfinite)):
        excl.append(
            Exclusion(reason=f"weight '{name}' is NaN/±inf", count=int(np.sum(col.nonfinite)))
        )
    zero = valid & (w == 0)
    if int(np.sum(zero)):
        excl.append(Exclusion(reason=f"weight '{name}' is 0", count=int(np.sum(zero))))
    return np.where(valid, w, 0.0), excl


def _group_codes(frame: Frame, by: list[str]) -> tuple[Any, list[tuple[Any, ...]]]:
    """Row → group code and the group keys (NULL keys form their own group)."""
    import pandas as pd  # noqa: PLC0415 - optional dependency

    n = frame.n_rows
    if not by:
        return np.zeros(n, dtype=np.int64), [()]
    combined = np.zeros(n, dtype=np.int64)
    uniques_per = []
    for name in by:
        codes, uniques = pd.factorize(frame[name].values, use_na_sentinel=True, sort=True)
        codes = np.where(codes < 0, len(uniques), codes)  # NULL → extra level
        levels = [*list(uniques), None]
        combined = combined * len(levels) + codes
        uniques_per.append(levels)
        if combined.max(initial=0) > 2**62:
            raise EngineError("too_many_groups", "Too many group combinations.")
    present, inverse = np.unique(combined, return_inverse=True)
    if len(present) > MAX_GROUPS:
        raise EngineError(
            "too_many_groups",
            f"{len(present):,} groups exceed the limit of {MAX_GROUPS}. Group by fewer or "
            "coarser columns.",
        )
    keys = []
    sizes = [len(levels) for levels in uniques_per]
    for code in present:
        parts = []
        rem = int(code)
        for size in reversed(sizes):
            parts.append(rem % size)
            rem //= size
        parts.reverse()
        keys.append(tuple(uniques_per[i][p] for i, p in enumerate(parts)))
    return inverse, keys


def _histogram(x: Any, w: Any | None) -> dict[str, Any] | None:
    if x.size == 0:
        return None
    lo, hi = float(np.min(x)), float(np.max(x))
    if lo == hi:
        return {"edges": [lo, hi], "counts": [float(np.sum(w)) if w is not None else x.size]}
    edges = np.histogram_bin_edges(x, bins="auto")
    if len(edges) - 1 > MAX_HIST_BINS:
        edges = np.linspace(lo, hi, MAX_HIST_BINS + 1)
    counts, edges = np.histogram(x, bins=edges, weights=w)
    return {
        "edges": [float(e) for e in edges],
        "counts": [as_json_scalar(c) for c in counts],
    }


# --- desc.summary ---------------------------------------------------------------------
class SummaryConfig(StrictConfig):
    variables: list[VariableRef] = Field(min_length=1, max_length=MAX_VARIABLES)
    group_by: list[str] = Field(default_factory=list, max_length=MAX_GROUP_COLUMNS)
    weight: str | None = None
    weight_type: num.WeightType = "frequency"
    convention: num.Convention = Field(
        "sample",
        description="sample: variance/SD divide by N−1, adjusted shape G1/G2, mean CI; "
        "population: divide by N, moment shape g1/g2, no sampling interval",
    )
    quantile_method: num.QuantileMethod = "linear"
    quantiles: list[float] = Field(
        default_factory=lambda: [0.05, 0.25, 0.5, 0.75, 0.95], max_length=20
    )
    ci_level: float = Field(0.95, gt=0.5, lt=1)

    @model_validator(mode="after")
    def _check(self) -> SummaryConfig:
        if any(not 0 <= p <= 1 for p in self.quantiles):
            raise ValueError("quantiles must be between 0 and 1")
        names = [v.column for v in self.variables]
        if len(set(names)) != len(names):
            raise ValueError("variables must be distinct")
        if set(names) & set(self.group_by):
            raise ValueError("a column cannot be both a variable and a grouping column")
        if self.weight is not None and self.weight in names:
            raise ValueError("the weight column cannot also be a variable")
        return self


SUMMARY_COLUMNS = [
    "variable",
    "n",
    "n_missing",
    "n_nonfinite",
    "mean",
    "sd",
    "se_mean",
    "ci_low",
    "ci_high",
    "min",
    "q1",
    "median",
    "q3",
    "max",
    "iqr",
    "mad",
    "range",
    "sum",
    "variance",
    "cv",
    "skewness",
    "excess_kurtosis",
]


class SummaryMethod(FrameMethod):
    id = "desc.summary"
    family = "descriptive"
    title = "Summary statistics"
    purpose = (
        "Central tendency, dispersion, quantiles and shape of numeric variables, optionally "
        "per group and weighted."
    )
    roles = (
        VariableRole(
            name="variables",
            description="Numeric variables to summarise",
            scales=list(NUMERIC_SCALES),
            min_count=1,
            max_count=MAX_VARIABLES,
        ),
        VariableRole(
            name="group_by",
            description="Optional grouping columns (string, integer, boolean or date)",
            scales=[MeasurementScale.NOMINAL, MeasurementScale.ORDINAL, MeasurementScale.BINARY],
            min_count=0,
            max_count=MAX_GROUP_COLUMNS,
        ),
        VariableRole(
            name="weight",
            description="Optional frequency (replication) or analytic (precision) weight",
            scales=[MeasurementScale.RATIO],
            min_count=0,
            max_count=1,
        ),
    )
    config_model = SummaryConfig
    assumptions = (
        Assumption(
            id="independence",
            statement="The mean's confidence interval assumes independent observations.",
            assessable=False,
        ),
        Assumption(
            id="t_approximation",
            statement="The t-interval assumes the sample mean is approximately normal "
            "(reasonable for large n unless the data are very skewed or heavy-tailed).",
            assessable=False,
            diagnostic="Skewness and excess kurtosis are reported to judge this.",
        ),
    )
    sample_requirements = (
        "≥1 finite value for location/range; ≥2 for sample variance/SD/CI; ≥3 for adjusted "
        "skewness; ≥4 for adjusted excess kurtosis."
    )
    missing_policy = (
        "Available-case per variable: NULL and non-finite (NaN/±inf) values are excluded and "
        "counted separately; rows with a missing/zero weight are excluded and counted."
    )
    computation = (
        "Exact over all rows (no sampling), float64, corrected two-pass moments; O(n log n) "
        "per variable for quantiles; memory ≈ 8 bytes × rows × loaded columns."
    )
    outputs = (
        "n, missing and non-finite counts, mean, SD, SE and t-interval of the mean, min, "
        "quartiles, median, max, IQR, MAD, range, sum, variance, CV, skewness, excess "
        "kurtosis, requested quantiles, histogram data",
    )
    interpretation_rules = (
        "Descriptive statistics describe this data; they do not by themselves support "
        "claims about causes or about other populations.",
        "CV is reported only for ratio-scale variables with a positive mean.",
        "Skewness |G1| > 1 is described as strong asymmetry; the median may then represent a "
        "typical value better than the mean.",
    )
    limitations = (
        "Quantiles, shape and the mean's SE/CI are not computed for analytic weights "
        "(they require a survey design specification).",
        "Inputs above 20,000,000 rows are refused rather than sampled.",
        "Floating-point results can differ in the last digits across platforms/library "
        "versions; tests use explicit tolerances.",
    )
    references = (HF1996, JOANES, CGL, NIST_STRD)

    def validate(self, schema: DatasetSchema, config: SummaryConfig) -> list[Notice]:
        notices: list[Notice] = []
        for v in config.variables:
            col = require_numeric(schema, v.column)
            scale = scale_of(col, v.scale)
            if scale not in NUMERIC_SCALES:
                raise EngineError(
                    "invalid_variable",
                    f"'{v.column}' is declared {scale.value}; means and SDs need an interval "
                    "or ratio variable. Use a frequency table for ordinal/nominal data.",
                    {"column": v.column},
                )
        for g in config.group_by:
            gcol = column_schema(schema, g)
            if gcol.logical_type not in GROUPABLE:
                raise EngineError(
                    "invalid_variable",
                    f"Cannot group by '{g}' ({gcol.logical_type.value}); bin it first.",
                    {"column": g},
                )
        _validate_weight(schema, config.weight)
        return notices

    def columns(self, config: SummaryConfig) -> list[str]:
        cols = [v.column for v in config.variables]
        return [*cols, config.weight] if config.weight else cols

    def native_columns(self, config: SummaryConfig) -> list[str]:
        return list(config.group_by)

    def _stats_for(
        self,
        col: Column,
        rows: Any,
        weights: Any | None,
        config: SummaryConfig,
        scale: MeasurementScale,
    ) -> tuple[dict[str, Any], dict[str, str], list[float | None], dict[str, Any] | None]:
        """Statistics for one variable over the selected rows."""
        wt = config.weight_type if weights is not None else None
        valid = col.valid[rows]
        if weights is not None:
            valid = valid & (weights[rows] > 0)
        x = col.values[rows][valid]
        w = weights[rows][valid] if weights is not None else None
        out: dict[str, Any] = {
            "variable": col.name,
            "n_missing": int(np.sum(col.null[rows])),
            "n_nonfinite": int(np.sum(col.nonfinite[rows])),
        }
        reasons: dict[str, str] = {}
        qvals: list[float | None] = [None] * len(config.quantiles)

        def undefined(keys: list[str], why: str) -> None:
            for k in keys:
                out[k] = None
                reasons[k] = why

        all_stats = [s for s in SUMMARY_COLUMNS if s not in out and s != "variable"]
        if x.size == 0:
            out["n"] = 0
            undefined([s for s in all_stats if s != "n"], "no valid observations")
            return out, reasons, qvals, None
        m = num.moments(x, w, config.weight_type)
        out["n"] = int(m.n) if float(m.n).is_integer() else m.n
        if m.n_eff is not None:
            out["n_eff"] = m.n_eff
        out["mean"] = finite_or_none(m.mean)
        out["sum"] = finite_or_none(m.total)
        out["min"], out["max"] = float(np.min(x)), float(np.max(x))
        out["range"] = finite_or_none(out["max"] - out["min"])
        var, why = num.variance(m, config.convention, wt)
        if var is None:
            undefined(["variance", "sd", "se_mean", "ci_low", "ci_high", "cv"], why or "")
        else:
            out["variance"] = finite_or_none(var)
            sd = math.sqrt(var)
            out["sd"] = finite_or_none(sd)
            if wt == "analytic":
                undefined(
                    ["se_mean", "ci_low", "ci_high"],
                    "SE/CI of a mean with analytic weights requires a survey design",
                )
            elif config.convention == "population":
                undefined(
                    ["se_mean", "ci_low", "ci_high"],
                    "data declared as the whole population: no sampling interval",
                )
            else:
                se, lo, hi = num.t_interval(m.mean, sd, m.n, config.ci_level)
                out["se_mean"], out["ci_low"], out["ci_high"] = (
                    finite_or_none(se),
                    finite_or_none(lo),
                    finite_or_none(hi),
                )
            if scale is not MeasurementScale.RATIO:
                undefined(["cv"], "CV needs a ratio-scale variable (true zero)")
            elif m.mean <= 0:
                undefined(["cv"], "CV is not meaningful for a non-positive mean")
            else:
                out["cv"] = finite_or_none(sd / m.mean)
        for key, fn in (("skewness", num.skewness), ("excess_kurtosis", num.excess_kurtosis)):
            val, why = fn(m, config.convention, wt)
            if val is None:
                undefined([key], why or "")
            else:
                out[key] = finite_or_none(val)
        hist = _histogram(x, w)
        if wt == "analytic":
            undefined(
                ["q1", "median", "q3", "iqr", "mad"],
                "quantiles are not defined for analytic weights",
            )
            return out, reasons, qvals, hist
        q1, med, q3 = num.quantiles(x, [0.25, 0.5, 0.75], config.quantile_method, w)
        out["q1"], out["median"], out["q3"], out["iqr"] = q1, med, q3, q3 - q1
        out["mad"] = num.quantiles(np.abs(x - med), [0.5], "linear", w)[0]
        if config.quantiles:
            qvals = list(num.quantiles(x, config.quantiles, config.quantile_method, w))
        if hist is not None:
            hist["box"] = {"q1": q1, "median": med, "q3": q3, "min": out["min"], "max": out["max"]}
        return out, reasons, qvals, hist

    def compute(
        self, frame: Frame, config: SummaryConfig, ctx: ExecutionContext
    ) -> StatisticalResult:
        weights, wexcl = _weights(frame, config.weight, config.weight_type)
        codes, keys = _group_codes(frame, config.group_by)
        weighted_cols = ["sum_weights", "n_eff"] if config.weight_type == "analytic" else []
        stat_cols = [c for c in SUMMARY_COLUMNS if c != "variable"]
        rows_out: list[list[Any]] = []
        q_rows: list[list[Any]] = []
        undefined_rows: list[list[Any]] = []
        estimates: list[Estimate] = []
        charts: dict[str, Any] = {"histograms": []}
        used = np.zeros(frame.n_rows, dtype=bool)
        exclusions = list(wexcl)
        for v in config.variables:
            col = frame[v.column]
            if int(np.sum(col.null)):
                exclusions.append(
                    Exclusion(reason=f"'{v.column}' is NULL", count=int(np.sum(col.null)))
                )
            if int(np.sum(col.nonfinite)):
                exclusions.append(
                    Exclusion(reason=f"'{v.column}' is NaN/±inf", count=int(np.sum(col.nonfinite)))
                )
            ok = col.valid if weights is None else col.valid & (weights > 0)
            used |= ok
        for gi, key in enumerate(keys):
            ctx.check_cancelled()
            rows = codes == gi
            gkey = [as_json_scalar(k) for k in key]
            for v in config.variables:
                col = frame[v.column]
                scale = scale_of(col.schema, v.scale)
                out, reasons, qvals, hist = self._stats_for(col, rows, weights, config, scale)
                if config.weight_type == "analytic" and weights is not None:
                    sel = rows & col.valid & (weights > 0)
                    out["sum_weights"] = float(np.sum(weights[sel]))
                    out.setdefault("n_eff", None)
                rows_out.append([*gkey, v.column, *[out.get(c) for c in stat_cols + weighted_cols]])
                for p, qv in zip(config.quantiles, qvals, strict=True):
                    q_rows.append([*gkey, v.column, p, qv])
                for stat, why in reasons.items():
                    undefined_rows.append([*gkey, v.column, stat, why])
                if hist is not None and len(charts["histograms"]) < MAX_VARIABLES:
                    charts["histograms"].append(
                        {"group": gkey, "variable": v.column, "unit": col.schema.unit, **hist}
                    )
                if not config.group_by:
                    estimates.extend(self._estimates(col, out, reasons, config))
        group_cols = list(config.group_by)
        tables = [
            ResultTable(
                name="summary",
                columns=[*group_cols, "variable", *stat_cols, *weighted_cols],
                rows=rows_out,
                note=f"Variance/SD convention: {config.convention}; quantiles: "
                f"{num.QUANTILE_METHOD_INFO[config.quantile_method]}; "
                f"{int(config.ci_level * 100)}% t-interval for the mean.",
            )
        ]
        if config.quantiles:
            tables.append(
                ResultTable(
                    name="quantiles",
                    columns=[*group_cols, "variable", "p", "value"],
                    rows=q_rows,
                    note=num.QUANTILE_METHOD_INFO[config.quantile_method],
                )
            )
        if undefined_rows:
            tables.append(
                ResultTable(
                    name="undefined",
                    columns=[*group_cols, "variable", "statistic", "reason"],
                    rows=undefined_rows,
                )
            )
        return StatisticalResult(
            analysis_kind=self.id,
            variables={
                "variables": [v.column for v in config.variables],
                "group_by": group_cols,
                "weight": [config.weight] if config.weight else [],
            },
            sample=SampleAccounting(
                n_rows=frame.n_rows,
                n_used=int(np.sum(used)),
                exclusions=exclusions,
                missing_policy=self.missing_policy,
            ),
            estimates=estimates,
            tables=tables,
            interpretation=self._interpret(rows_out, group_cols, config),
            charts=charts,
        )

    def _estimates(
        self, col: Column, out: dict[str, Any], reasons: dict[str, str], config: SummaryConfig
    ) -> list[Estimate]:
        mean = Estimate(
            name=f"mean({col.name})",
            value=out.get("mean"),
            se=out.get("se_mean"),
            ci_low=out.get("ci_low"),
            ci_high=out.get("ci_high"),
            ci_level=config.ci_level if out.get("ci_low") is not None else None,
            ci_method="Student t" if out.get("ci_low") is not None else None,
            unit=_unit(col),
            undefined_reason=reasons.get("mean"),
        )
        return [
            mean,
            Estimate(
                name=f"median({col.name})",
                value=out.get("median"),
                unit=_unit(col),
                undefined_reason=reasons.get("median"),
            ),
            Estimate(
                name=f"sd({col.name})",
                value=out.get("sd"),
                unit=_unit(col),
                undefined_reason=reasons.get("sd"),
            ),
        ]

    def _interpret(
        self, rows: list[list[Any]], group_cols: list[str], config: SummaryConfig
    ) -> list[str]:
        idx = {c: i + len(group_cols) for i, c in enumerate(SUMMARY_COLUMNS)}
        notes = []
        for r in rows[:MAX_VARIABLES]:
            label = r[idx["variable"]] + (
                f" ({', '.join(str(g) for g in r[: len(group_cols)])})" if group_cols else ""
            )
            n, missing = r[idx["n"]], r[idx["n_missing"]] + r[idx["n_nonfinite"]]
            if not n:
                notes.append(f"{label}: no valid observations.")
                continue
            skew = r[idx["skewness"]]
            if skew is not None and abs(skew) > 1:
                side = "right" if skew > 0 else "left"
                notes.append(
                    f"{label} is strongly {side}-skewed (skewness {skew:.2f}); the median "
                    f"({r[idx['median']]}) may describe a typical value better than the mean."
                )
            total = n + missing if not config.weight else None
            if total and missing / total > 0.05:
                notes.append(
                    f"{label}: {missing} of {total} values are missing or non-finite; results "
                    "describe only the observed values."
                )
        return notes


# --- desc.outliers --------------------------------------------------------------------
class OutlierConfig(StrictConfig):
    variable: VariableRef
    rule: Literal["iqr", "zscore", "modified_z"] = "iqr"
    threshold: float | None = Field(
        None, gt=0, description="IQR multiplier k (1.5), |z| (3) or |modified z| (3.5)"
    )
    quantile_method: num.QuantileMethod = "linear"


DEFAULT_THRESHOLD = {"iqr": 1.5, "zscore": 3.0, "modified_z": 3.5}


class OutlierMethod(FrameMethod):
    id = "desc.outliers"
    family = "descriptive"
    title = "Outlier screening"
    purpose = (
        "Flags unusually small or large values for review using Tukey fences, z-scores or "
        "modified z-scores. Nothing is removed or changed."
    )
    roles = (
        VariableRole(name="variable", description="Numeric variable", scales=list(NUMERIC_SCALES)),
    )
    config_model = OutlierConfig
    assumptions = (
        Assumption(
            id="zscore_masking",
            statement="z-scores use the mean and SD, which outliers themselves inflate "
            "(masking); the modified z-score (median/MAD) and IQR rule are more robust.",
            assessable=False,
        ),
    )
    sample_requirements = "≥2 finite values (z-score), ≥1 (IQR, modified z)."
    missing_policy = "NULL and non-finite values are excluded and counted; never flagged."
    computation = "Exact, O(n log n); flagged-row list capped at 200 (count is exact)."
    outputs = (
        "thresholds, counts below/above, flagged row numbers with value and score, box data",
    )
    interpretation_rules = (
        "A flagged value is a candidate for review, not an error; check its source before "
        "excluding it, and report any exclusion.",
    )
    limitations = (
        "Univariate screening only; multivariate outliers are not detected.",
        "Fixed thresholds flag a predictable share of points in large normal samples.",
    )
    references = (
        Reference(citation="Tukey, J. W. (1977). Exploratory Data Analysis. Addison-Wesley."),
        Reference(
            citation="Iglewicz, B. & Hoaglin, D. C. (1993). How to Detect and Handle "
            "Outliers. ASQC Quality Press."
        ),
        HF1996,
    )

    def validate(self, schema: DatasetSchema, config: OutlierConfig) -> list[Notice]:
        col = require_numeric(schema, config.variable.column)
        if scale_of(col, config.variable.scale) not in NUMERIC_SCALES:
            raise EngineError(
                "invalid_variable",
                "Outlier screening needs an interval or ratio variable.",
                {"column": col.name},
            )
        return []

    def columns(self, config: OutlierConfig) -> list[str]:
        return [config.variable.column]

    def compute(
        self, frame: Frame, config: OutlierConfig, ctx: ExecutionContext
    ) -> StatisticalResult:
        col = frame[config.variable.column]
        valid = col.valid
        x = col.values[valid]
        row_numbers = np.nonzero(valid)[0] + 1  # 1-based position in the snapshot
        k = config.threshold or DEFAULT_THRESHOLD[config.rule]
        estimates: list[Estimate] = []
        score: Any = None
        lower = upper = None
        reason = None
        unit = _unit(col)
        if x.size == 0:
            reason = "no valid observations"
        elif config.rule == "iqr":
            q1, q3 = num.quantiles(x, [0.25, 0.75], config.quantile_method)
            iqr = q3 - q1
            lower, upper = q1 - k * iqr, q3 + k * iqr
            score = np.where(x < lower, (x - q1) / iqr if iqr else -np.inf, 0.0)
            score = np.where(x > upper, (x - q3) / iqr if iqr else np.inf, score)
            estimates += [
                Estimate(name="q1", value=q1, unit=unit),
                Estimate(name="q3", value=q3, unit=unit),
                Estimate(name="iqr", value=iqr, unit=unit),
            ]
        elif config.rule == "zscore":
            if x.size < 2:
                reason = "z-scores need at least 2 observations"
            else:
                m = num.moments(x)
                sd = math.sqrt(m.m2 / (m.n - 1))
                if sd == 0:
                    reason = "zero standard deviation (all values equal)"
                else:
                    score = (x - m.mean) / sd
                    lower, upper = m.mean - k * sd, m.mean + k * sd
                    estimates += [
                        Estimate(name="mean", value=m.mean, unit=unit),
                        Estimate(name="sd", value=sd, unit=unit),
                    ]
        else:
            med = float(np.median(x))
            mad = float(np.median(np.abs(x - med)))
            if mad == 0:
                reason = (
                    "MAD is 0 (at least half the values are identical); modified z-scores "
                    "are undefined"
                )
            else:
                score = 0.6745 * (x - med) / mad
                lower, upper = med - k * mad / 0.6745, med + k * mad / 0.6745
                estimates += [
                    Estimate(name="median", value=med, unit=unit),
                    Estimate(name="mad", value=mad, unit=unit),
                ]
        flagged_rows: list[list[Any]] = []
        n_low = n_high = None
        if reason is None and lower is not None and upper is not None:
            low, high = x < lower, x > upper
            n_low, n_high = int(np.sum(low)), int(np.sum(high))
            idx = np.nonzero(low | high)[0]
            sc = np.asarray(score)[idx]
            order = idx[np.argsort(-np.abs(sc), kind="stable")][:MAX_FLAGGED_ROWS]
            for i in order:
                s = float(np.asarray(score)[i])
                flagged_rows.append(
                    [
                        int(row_numbers[i]),
                        float(x[i]),
                        "below" if x[i] < lower else "above",
                        s if math.isfinite(s) else None,
                    ]
                )
        estimates += [
            Estimate(
                name="lower_threshold",
                value=finite_or_none(lower),
                unit=unit,
                undefined_reason=reason,
            ),
            Estimate(
                name="upper_threshold",
                value=finite_or_none(upper),
                unit=unit,
                undefined_reason=reason,
            ),
        ]
        n_flag = None if n_low is None or n_high is None else n_low + n_high
        rule_text = {
            "iqr": f"outside [Q1 − {k}·IQR, Q3 + {k}·IQR]",
            "zscore": f"|z| > {k} (z = (x − mean)/SD)",
            "modified_z": f"|0.6745·(x − median)/MAD| > {k}",
        }[config.rule]
        interpretation = []
        if n_flag is not None:
            pct = 100 * n_flag / x.size if x.size else 0
            interpretation.append(
                f"{n_flag} of {x.size} values ({pct:.2f}%) are {rule_text}. These are "
                "candidates for review, not errors; nothing was removed."
            )
        else:
            interpretation.append(f"Outliers could not be screened: {reason}.")
        return StatisticalResult(
            analysis_kind=self.id,
            variables={"variable": [col.name]},
            sample=SampleAccounting(
                n_rows=frame.n_rows,
                n_used=int(x.size),
                exclusions=[
                    e
                    for e in (
                        Exclusion(reason="NULL", count=int(np.sum(col.null))),
                        Exclusion(reason="NaN/±inf", count=int(np.sum(col.nonfinite))),
                    )
                    if e.count
                ],
                missing_policy=self.missing_policy,
            ),
            estimates=estimates,
            tables=[
                ResultTable(
                    name="counts",
                    columns=["rule", "threshold", "n_below", "n_above", "n_flagged", "n_valid"],
                    rows=[[config.rule, k, n_low, n_high, n_flag, int(x.size)]],
                    note=rule_text,
                ),
                ResultTable(
                    name="flagged",
                    columns=["row_number", "value", "side", "score"],
                    rows=flagged_rows,
                    truncated=n_flag is not None and n_flag > MAX_FLAGGED_ROWS,
                    note="row_number is the 1-based position in the input snapshot; sorted by "
                    "|score| (most extreme first)",
                ),
            ],
            interpretation=interpretation,
            charts={"histogram": _histogram(x, None), "thresholds": [lower, upper]}
            if x.size
            else {},
        )


__all__ = ["OutlierMethod", "SummaryMethod"]
