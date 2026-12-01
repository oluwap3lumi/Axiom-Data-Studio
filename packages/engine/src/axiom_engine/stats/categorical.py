"""Categorical descriptive methods computed in DuckDB (exact, scalable, native values):
frequency tables, cross-tabulations and missingness.

Values keep their native types (exact integers, decimals, dates); NULL, NaN/±inf and blank
strings are reported as distinct kinds and never merged or recoded.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from pydantic import Field, model_validator

from axiom_engine.contracts.envelope import Notice
from axiom_engine.contracts.schema import (
    DatasetSchema,
    LogicalType,
    quote_ident,
    quote_literal,
)
from axiom_engine.contracts.stats import (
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
    MAX_ROWS,
    StatMethod,
    StrictConfig,
    as_json_scalar,
    column_schema,
    require_numeric,
    scale_of,
)

MAX_CATEGORIES = 1000
MAX_XTAB_LEVELS = 100
MAX_MISSING_COLUMNS = 500
MAX_PATTERN_COLUMNS = 30
MAX_PATTERNS = 20
ORDERED_SCALES = (MeasurementScale.ORDINAL, MeasurementScale.INTERVAL, MeasurementScale.RATIO)

WILSON = Reference(
    citation="Wilson, E. B. (1927). Probable inference, the law of succession, and "
    "statistical inference. JASA 22(158), 209–212.",
    url="https://doi.org/10.1080/01621459.1927.10502953",
)
AGRESTI = Reference(
    citation="Agresti, A. (2013). Categorical Data Analysis (3rd ed.). Wiley.",
)


def _src(path: Path) -> str:
    return f"read_parquet({quote_literal(str(path))})"


def _kind_expr(name: str, ltype: LogicalType) -> str:
    """SQL classifying each value: 'value' | 'missing' (NULL) | 'non-finite' (NaN/±inf)."""
    q = quote_ident(name)
    if ltype is LogicalType.FLOAT:
        return (
            f"CASE WHEN {q} IS NULL THEN 'missing' WHEN NOT isfinite({q}) THEN 'non-finite' "
            "ELSE 'value' END"
        )
    return f"CASE WHEN {q} IS NULL THEN 'missing' ELSE 'value' END"


def _label_expr(name: str, ltype: LogicalType) -> str:
    """Value used as category: native value, or a text label for non-finite floats."""
    q = quote_ident(name)
    if ltype is LogicalType.FLOAT:
        return f"CASE WHEN {q} IS NOT NULL AND NOT isfinite({q}) THEN CAST({q} AS VARCHAR) END"
    return "NULL"


def _weight_check(con: Any, path: Path, weight: str | None) -> tuple[str, str, list[Exclusion]]:
    """(weight SQL expression, validity predicate, exclusions)."""
    if weight is None:
        return "1", "TRUE", []
    q = quote_ident(weight)
    row = con.execute(
        f"SELECT count(*) FILTER ({q} < 0), count(*) FILTER ({q} <> floor({q})), "
        f"count(*) FILTER ({q} IS NULL), count(*) FILTER (NOT isfinite(CAST({q} AS DOUBLE))), "
        f"count(*) FILTER ({q} = 0) FROM {_src(path)}"
    ).fetchone()
    neg, frac, null, nonfinite, zero = (int(v or 0) for v in row)
    if neg:
        raise EngineError(
            "invalid_weight", f"Weight column '{weight}' has negative values.", {"column": weight}
        )
    if frac:
        raise EngineError(
            "invalid_weight",
            f"Frequency weights in '{weight}' must be whole numbers.",
            {"column": weight},
        )
    excl = [
        Exclusion(reason=r, count=c)
        for r, c in (
            (f"weight '{weight}' is NULL", null),
            (f"weight '{weight}' is NaN/±inf", nonfinite),
            (f"weight '{weight}' is 0", zero),
        )
        if c
    ]
    pred = f"({q} IS NOT NULL AND isfinite(CAST({q} AS DOUBLE)) AND {q} > 0)"
    return f"CAST({q} AS DOUBLE)", pred, excl


def _row_count(con: Any, path: Path) -> int:
    row = con.execute(f"SELECT count(*) FROM {_src(path)}").fetchone()
    n = int(row[0]) if row else 0
    if n > MAX_ROWS:
        raise EngineError("too_many_rows", f"The input has {n:,} rows; the limit is {MAX_ROWS:,}.")
    return n


def _pct(part: float, whole: float) -> float | None:
    return 100.0 * part / whole if whole else None


def _num(v: Any) -> Any:
    return as_json_scalar(v)


# --- desc.frequency -------------------------------------------------------------------
class FrequencyConfig(StrictConfig):
    variable: VariableRef
    weight: str | None = Field(None, description="Optional frequency (replication) weight")
    order: str | None = Field(
        None,
        pattern="^(count|value)$",
        description="count (descending) or value; default: count for nominal/binary, value "
        "for ordered scales",
    )
    ci_level: float = Field(0.95, gt=0.5, lt=1)


class FrequencyMethod(StatMethod):
    id = "desc.frequency"
    family = "descriptive"
    title = "Frequency table"
    purpose = (
        "Counts and percentages of each category, with missing and non-finite values shown "
        "separately and Wilson intervals for the proportions."
    )
    roles = (
        VariableRole(
            name="variable",
            description="Any column (continuous numeric columns should be binned first)",
            scales=list(MeasurementScale),
        ),
        VariableRole(
            name="weight",
            description="Optional frequency weight",
            scales=[MeasurementScale.RATIO],
            min_count=0,
        ),
    )
    config_model = FrequencyConfig
    sample_requirements = "Any number of rows."
    missing_policy = (
        "NULL ('missing') and NaN/±inf ('non-finite') appear as their own rows. 'percent' uses "
        "all rows; 'valid_percent' and intervals use only valid values."
    )
    computation = (
        f"Exact SQL GROUP BY in DuckDB; at most {MAX_CATEGORIES} categories are listed "
        "(the rest are summed in an 'other' row with an exact count)."
    )
    outputs = (
        "count, percent, valid percent, cumulative valid percent (ordered scales only), "
        "Wilson interval for each valid proportion (unweighted only)",
    )
    interpretation_rules = (
        "Cumulative percentages are shown only for ordered scales; for nominal data the order "
        "of categories carries no meaning.",
    )
    limitations = (
        "Intervals assume independent observations (simple random sampling); they are not "
        "computed for weighted tables.",
    )
    references = (WILSON, AGRESTI)

    def validate(self, schema: DatasetSchema, config: FrequencyConfig) -> list[Notice]:
        col = column_schema(schema, config.variable.column)
        notices = []
        if col.logical_type in {LogicalType.FLOAT, LogicalType.DECIMAL}:
            notices.append(
                Notice(
                    code="continuous_frequency",
                    message=f"'{col.name}' is continuous; each distinct value becomes a "
                    "category. Consider binning it first.",
                    column=col.name,
                )
            )
        if config.weight:
            require_numeric(schema, config.weight)
        return notices

    def execute(
        self, path: Path, schema: DatasetSchema, config: FrequencyConfig, ctx: ExecutionContext
    ) -> StatisticalResult:
        col = column_schema(schema, config.variable.column)
        scale = scale_of(col, config.variable.scale)
        order = config.order or ("value" if scale in ORDERED_SCALES else "count")
        q = quote_ident(col.name)
        with ctx.connect() as con:
            n_rows = _row_count(con, path)
            wexpr, wpred, excl = _weight_check(con, path, config.weight)
            kind = _kind_expr(col.name, col.logical_type)
            label = _label_expr(col.name, col.logical_type)
            rows = con.execute(
                f"SELECT {kind} AS k, CASE WHEN {kind} = 'value' THEN {q} END AS v, "
                f"{label} AS lbl, count(*) AS n_rows, sum({wexpr}) AS w "
                f"FROM {_src(path)} WHERE {wpred} GROUP BY ALL"
            ).fetchall()
        ctx.check_cancelled()
        valid = [r for r in rows if r[0] == "value"]
        other = [r for r in rows if r[0] != "value"]
        if order == "count":
            valid.sort(key=lambda r: (-float(r[4]), str(r[1])))
        else:
            valid.sort(key=lambda r: r[1])
        weighted = config.weight is not None
        total = float(sum(float(r[4]) for r in rows))
        valid_total = float(sum(float(r[4]) for r in valid))
        shown, rest = valid[:MAX_CATEGORIES], valid[MAX_CATEGORIES:]
        out_rows: list[list[Any]] = []
        cum = 0.0
        cumulative = scale in ORDERED_SCALES and order == "value"
        for r in shown:
            count = float(r[4])
            cum += count
            ci = None if weighted else num.wilson_interval(count, valid_total, config.ci_level)
            out_rows.append(
                [
                    _num(r[1]),
                    "value",
                    _num(count),
                    _pct(count, total),
                    _pct(count, valid_total),
                    _pct(cum, valid_total) if cumulative else None,
                    100 * ci[0] if ci else None,
                    100 * ci[1] if ci else None,
                ]
            )
        if rest:
            count = float(sum(float(r[4]) for r in rest))
            out_rows.append(
                [
                    f"(other: {len(rest)} categories)",
                    "other",
                    _num(count),
                    _pct(count, total),
                    _pct(count, valid_total),
                    None,
                    None,
                    None,
                ]
            )
        for r in sorted(other, key=lambda r: (r[0], str(r[2]))):
            count = float(r[4])
            out_rows.append([r[2], r[0], _num(count), _pct(count, total), None, None, None, None])
        n_missing = sum(int(r[3]) for r in rows if r[0] == "missing")
        n_nonfinite = sum(int(r[3]) for r in rows if r[0] == "non-finite")
        excl += [
            Exclusion(reason=f"'{col.name}' is NULL", count=n_missing),
            Exclusion(reason=f"'{col.name}' is NaN/±inf", count=n_nonfinite),
        ]
        n_used = sum(int(r[3]) for r in valid)
        interp = [
            f"{len(valid)} distinct valid values over {_num(valid_total)} "
            f"{'weighted ' if weighted else ''}observations."
        ]
        if valid and order == "count":
            top = valid[0]
            interp.append(
                f"Most frequent: {_num(top[1])!s} ({_pct(float(top[4]), valid_total):.1f}% of "
                "valid values)."
            )
        if rest:
            interp.append(
                f"Only the first {MAX_CATEGORIES} categories are listed; the remaining "
                f"{len(rest)} are combined in 'other'."
            )
        return StatisticalResult(
            analysis_kind=self.id,
            variables={"variable": [col.name], "weight": [config.weight] if weighted else []},
            sample=SampleAccounting(
                n_rows=n_rows,
                n_used=n_used,
                exclusions=[e for e in excl if e.count],
                missing_policy=self.missing_policy,
            ),
            tables=[
                ResultTable(
                    name="frequencies",
                    columns=[
                        "value",
                        "kind",
                        "count",
                        "percent",
                        "valid_percent",
                        "cumulative_valid_percent",
                        "ci_low_percent",
                        "ci_high_percent",
                    ],
                    rows=out_rows,
                    truncated=bool(rest),
                    note=(
                        f"Ordered by {order}. "
                        + (
                            f"{int(config.ci_level * 100)}% Wilson score intervals for each "
                            "valid proportion."
                            if not weighted
                            else "Weighted counts (frequency weights); no intervals."
                        )
                    ),
                )
            ],
            interpretation=interp,
            charts={
                "bars": [
                    {"label": str(r[0]), "count": r[2]} for r in out_rows[:50] if r[1] == "value"
                ]
            },
        )


# --- desc.crosstab --------------------------------------------------------------------
class CrosstabConfig(StrictConfig):
    rows: VariableRef
    columns: VariableRef
    weight: str | None = None
    include_missing: bool = Field(
        True, description="Show NULL as its own '(missing)' category instead of excluding it"
    )

    @model_validator(mode="after")
    def _distinct(self) -> CrosstabConfig:
        if self.rows.column == self.columns.column:
            raise ValueError("row and column variables must differ")
        return self


class CrosstabMethod(StatMethod):
    id = "desc.crosstab"
    family = "descriptive"
    title = "Cross-tabulation"
    purpose = "Joint counts of two categorical variables with row, column and total percentages."
    roles = (
        VariableRole(
            name="rows",
            description="Row variable",
            scales=[MeasurementScale.NOMINAL, MeasurementScale.ORDINAL, MeasurementScale.BINARY],
        ),
        VariableRole(
            name="columns",
            description="Column variable",
            scales=[MeasurementScale.NOMINAL, MeasurementScale.ORDINAL, MeasurementScale.BINARY],
        ),
        VariableRole(
            name="weight",
            description="Optional frequency weight",
            scales=[MeasurementScale.RATIO],
            min_count=0,
        ),
    )
    config_model = CrosstabConfig
    sample_requirements = "Any number of rows."
    missing_policy = (
        "By default NULL is shown as a '(missing)' category; with include_missing=false rows "
        "where either variable is NULL are excluded and counted."
    )
    computation = (
        f"Exact SQL GROUP BY; at most {MAX_XTAB_LEVELS} levels per variable (refused beyond, "
        "recode first)."
    )
    outputs = ("cell counts, row %, column %, total %, margins",)
    interpretation_rules = (
        "Differences in row or column percentages describe association in this data, not "
        "causation. A test of independence is a separate inferential method.",
    )
    limitations = ("Continuous variables must be binned first.",)
    references = (AGRESTI,)

    def validate(self, schema: DatasetSchema, config: CrosstabConfig) -> list[Notice]:
        for v in (config.rows, config.columns):
            c = column_schema(schema, v.column)
            if c.logical_type in {LogicalType.FLOAT, LogicalType.DECIMAL}:
                raise EngineError(
                    "invalid_variable",
                    f"'{c.name}' is continuous; bin or recode it before cross-tabulating.",
                    {"column": c.name},
                )
        if config.weight:
            require_numeric(schema, config.weight)
        return []

    def execute(
        self, path: Path, schema: DatasetSchema, config: CrosstabConfig, ctx: ExecutionContext
    ) -> StatisticalResult:
        r, c = config.rows.column, config.columns.column
        qr, qc = quote_ident(r), quote_ident(c)
        with ctx.connect() as con:
            n_rows = _row_count(con, path)
            wexpr, wpred, excl = _weight_check(con, path, config.weight)
            where = wpred
            if not config.include_missing:
                nulls = con.execute(
                    f"SELECT count(*) FILTER ({qr} IS NULL OR {qc} IS NULL) FROM {_src(path)}"
                ).fetchone()
                n_null = int(nulls[0]) if nulls else 0
                if n_null:
                    excl.append(Exclusion(reason=f"'{r}' or '{c}' is NULL", count=n_null))
                where += f" AND {qr} IS NOT NULL AND {qc} IS NOT NULL"
            levels = con.execute(
                f"SELECT count(DISTINCT {qr}) + max(CASE WHEN {qr} IS NULL THEN 1 ELSE 0 END), "
                f"count(DISTINCT {qc}) + max(CASE WHEN {qc} IS NULL THEN 1 ELSE 0 END) "
                f"FROM {_src(path)} WHERE {where}"
            ).fetchone()
            nr, nc = (int(v or 0) for v in (levels or (0, 0)))
            if nr > MAX_XTAB_LEVELS or nc > MAX_XTAB_LEVELS:
                raise EngineError(
                    "too_many_categories",
                    f"Cross-tabulation is limited to {MAX_XTAB_LEVELS} levels per variable "
                    f"('{r}' has {nr}, '{c}' has {nc}). Recode or filter first.",
                )
            cells = con.execute(
                f"SELECT {qr}, {qc}, count(*), sum({wexpr}) FROM {_src(path)} WHERE {where} "
                "GROUP BY ALL"
            ).fetchall()
        ctx.check_cancelled()

        def sort_key(v: Any) -> tuple[int, Any]:
            return (1, "") if v is None else (0, v)

        row_levels = sorted({x[0] for x in cells}, key=sort_key)
        col_levels = sorted({x[1] for x in cells}, key=sort_key)
        counts = {(x[0], x[1]): float(x[3]) for x in cells}
        row_tot = {a: sum(counts.get((a, b), 0.0) for b in col_levels) for a in row_levels}
        col_tot = {b: sum(counts.get((a, b), 0.0) for a in row_levels) for b in col_levels}
        grand = sum(row_tot.values())

        def label(v: Any) -> Any:
            return "(missing)" if v is None else _num(v)

        long_rows = []
        for a in row_levels:
            for b in col_levels:
                n = counts.get((a, b), 0.0)
                long_rows.append(
                    [
                        label(a),
                        label(b),
                        _num(n),
                        _pct(n, row_tot[a]),
                        _pct(n, col_tot[b]),
                        _pct(n, grand),
                    ]
                )
        col_labels = [str(label(b)) for b in col_levels]
        wide = [
            [label(a), *[_num(counts.get((a, b), 0.0)) for b in col_levels], _num(row_tot[a])]
            for a in row_levels
        ]
        wide.append(["Total", *[_num(col_tot[b]) for b in col_levels], _num(grand)])
        n_used = sum(int(x[2]) for x in cells)
        return StatisticalResult(
            analysis_kind=self.id,
            variables={
                "rows": [r],
                "columns": [c],
                "weight": [config.weight] if config.weight else [],
            },
            sample=SampleAccounting(
                n_rows=n_rows,
                n_used=n_used,
                exclusions=[e for e in excl if e.count],
                missing_policy=self.missing_policy,
            ),
            tables=[
                ResultTable(
                    name="counts",
                    columns=[r, *col_labels, "Total"],
                    rows=wide,
                    note="Weighted counts" if config.weight else "Counts",
                ),
                ResultTable(
                    name="cells",
                    columns=[r, c, "count", "row_percent", "column_percent", "total_percent"],
                    rows=long_rows,
                    note="Percentages with a zero denominator are undefined (null).",
                ),
            ],
            interpretation=[
                f"{len(row_levels)} × {len(col_levels)} table over {_num(grand)} "
                f"{'weighted ' if config.weight else ''}observations. Percentages describe "
                "association in this data, not causation."
            ],
            charts={
                "heatmap": {
                    "rows": [str(label(a)) for a in row_levels],
                    "columns": col_labels,
                    "counts": [
                        [_num(counts.get((a, b), 0.0)) for b in col_levels] for a in row_levels
                    ],
                }
            },
        )


# --- desc.missingness -----------------------------------------------------------------
class MissingnessConfig(StrictConfig):
    columns: list[str] = Field(
        default_factory=list,
        max_length=MAX_MISSING_COLUMNS,
        description="Columns to examine (default: all)",
    )


class MissingnessMethod(StatMethod):
    id = "desc.missingness"
    family = "descriptive"
    title = "Missing-data summary"
    purpose = (
        "NULL, non-finite and blank-string counts per column, complete cases and the most "
        "common missingness patterns."
    )
    roles = (
        VariableRole(
            name="columns",
            description="Columns to examine (default: all)",
            scales=list(MeasurementScale),
            min_count=0,
            max_count=MAX_MISSING_COLUMNS,
        ),
    )
    config_model = MissingnessConfig
    sample_requirements = "Any number of rows."
    missing_policy = (
        "Missing = SQL NULL. NaN/±inf (float columns) and blank strings (empty or whitespace "
        "only) are counted separately and are not treated as missing."
    )
    computation = (
        f"Exact SQL aggregation; patterns use the first {MAX_PATTERN_COLUMNS} selected columns "
        f"and list the {MAX_PATTERNS} most frequent."
    )
    outputs = ("per-column counts and percentages, complete cases, missingness patterns",)
    interpretation_rules = (
        "Counts show how much is missing, not why. Whether data are missing completely at "
        "random cannot be established from these counts alone.",
    )
    limitations = ("Placeholder codes such as -999 or 'N/A' are not detected as missing.",)
    references = (
        Reference(
            citation="Little, R. J. A. & Rubin, D. B. (2019). Statistical Analysis with "
            "Missing Data (3rd ed.). Wiley."
        ),
    )

    def validate(self, schema: DatasetSchema, config: MissingnessConfig) -> list[Notice]:
        for name in config.columns:
            column_schema(schema, name)
        return []

    def execute(
        self, path: Path, schema: DatasetSchema, config: MissingnessConfig, ctx: ExecutionContext
    ) -> StatisticalResult:
        names = config.columns or [c.name for c in schema.columns][:MAX_MISSING_COLUMNS]
        cols = [column_schema(schema, n) for n in names]
        parts = []
        for c in cols:
            q = quote_ident(c.name)
            parts.append(f"count(*) FILTER ({q} IS NULL)")
            if c.logical_type is LogicalType.FLOAT:
                parts.append(f"count(*) FILTER ({q} IS NOT NULL AND NOT isfinite({q}))")
            else:
                parts.append("0")
            if c.logical_type is LogicalType.STRING:
                parts.append(f"count(*) FILTER (trim({q}) = '')")
            else:
                parts.append("0")
        complete_pred = (
            " AND ".join(
                f"{quote_ident(c.name)} IS NOT NULL"
                + (
                    f" AND isfinite({quote_ident(c.name)})"
                    if c.logical_type is LogicalType.FLOAT
                    else ""
                )
                for c in cols
            )
            or "TRUE"
        )
        pattern_cols = cols[:MAX_PATTERN_COLUMNS]
        with ctx.connect() as con:
            n_rows = _row_count(con, path)
            row = con.execute(
                f"SELECT {', '.join(parts)}, count(*) FILTER ({complete_pred}) FROM {_src(path)}"
            ).fetchone()
            patterns: list[Any] = []
            if pattern_cols:
                bits = " || ".join(
                    f"CASE WHEN {quote_ident(c.name)} IS NULL THEN '1' ELSE '0' END"
                    for c in pattern_cols
                )
                patterns = con.execute(
                    f"SELECT {bits} AS p, count(*) AS n FROM {_src(path)} GROUP BY p "
                    f"ORDER BY n DESC, p LIMIT {MAX_PATTERNS + 1}"
                ).fetchall()
        ctx.check_cancelled()
        vals = list(row or [])
        complete = int(vals[-1]) if vals else 0
        per_col: list[list[Any]] = []
        for i, c in enumerate(cols):
            null, nonfinite, blank = (int(v) for v in vals[3 * i : 3 * i + 3])
            per_col.append(
                [
                    c.name,
                    c.logical_type.value,
                    null,
                    _pct(null, n_rows),
                    nonfinite if c.logical_type is LogicalType.FLOAT else None,
                    blank if c.logical_type is LogicalType.STRING else None,
                ]
            )
        pattern_rows = []
        for p, n in patterns[:MAX_PATTERNS]:
            missing_cols = [pattern_cols[j].name for j, b in enumerate(p) if b == "1"]
            pattern_rows.append(
                [
                    ", ".join(missing_cols) or "(none missing)",
                    len(missing_cols),
                    int(n),
                    _pct(int(n), n_rows),
                ]
            )
        with_missing = sorted((r for r in per_col if r[2]), key=lambda r: -int(r[2]))
        interp = [
            f"{complete} of {n_rows} rows ({(_pct(complete, n_rows) or 0):.1f}%) are complete "
            f"across the {len(cols)} examined columns (no NULL or non-finite value)."
            if n_rows
            else "The table has no rows."
        ]
        if with_missing:
            top = with_missing[0]
            interp.append(f"Most missing: '{top[0]}' with {top[2]} NULL values ({top[3]:.1f}%).")
        return StatisticalResult(
            analysis_kind=self.id,
            variables={"columns": [c.name for c in cols]},
            sample=SampleAccounting(
                n_rows=n_rows, n_used=n_rows, missing_policy=self.missing_policy
            ),
            tables=[
                ResultTable(
                    name="columns",
                    columns=["column", "type", "n_null", "pct_null", "n_nonfinite", "n_blank"],
                    rows=per_col,
                    note="n_nonfinite applies to float columns, n_blank to string columns "
                    "(empty/whitespace-only); other cells are not applicable (null).",
                ),
                ResultTable(
                    name="patterns",
                    columns=["missing_columns", "n_missing_columns", "rows", "pct_rows"],
                    rows=pattern_rows,
                    truncated=len(patterns) > MAX_PATTERNS or len(cols) > MAX_PATTERN_COLUMNS,
                    note=f"NULL patterns over the first {len(pattern_cols)} examined columns.",
                ),
            ],
            interpretation=interp,
            charts={"bars": [{"label": r[0], "pct_null": r[3]} for r in per_col[:100]]},
        )


__all__ = ["CrosstabMethod", "FrequencyMethod", "MissingnessMethod"]
