"""KPI / metric contract and exact SQL aggregation.

A metric is defined explicitly (never inferred): what is counted or summed, over which rows
(filters), the denominator for rates and means, its unit, and which direction is desirable.
Every metric reduces to ``numerator / denominator`` (denominator absent for additive
metrics):

=================  ====================================  =================  ==========
kind               numerator                             denominator        additive
=================  ====================================  =================  ==========
``sum``            Σ column (finite values)              —                  yes
``count``          rows (or non-null values of column)   —                  yes
``count_distinct`` distinct non-null values              —                  **no**
``mean``           Σ column                              count of column    no (ratio)
``ratio``          aggregate A (with its own filters)    aggregate B        no (ratio)
=================  ====================================  =================  ==========

Exactness: sums of INTEGER/DECIMAL columns and counts are aggregated by DuckDB exactly
(HUGEINT/DECIMAL(38)) and handled as Python ``Decimal``; FLOAT sums are float64. Ratios are
computed from exact totals. A zero denominator gives an undefined value (``None`` + reason),
never 0.
"""

from __future__ import annotations

from decimal import Decimal
from pathlib import Path
from typing import Any, Literal

from pydantic import Field, model_validator

from axiom_engine.contracts.schema import (
    NUMERIC_TYPES,
    TEMPORAL_TYPES,
    ColumnSchema,
    DatasetSchema,
    LogicalType,
    quote_ident,
    quote_literal,
)
from axiom_engine.errors import EngineError
from axiom_engine.nodes.rows import Predicate, predicate_sql
from axiom_engine.stats.core import MAX_ROWS, StrictConfig, column_schema

Number = Decimal | float
Grain = Literal["day", "week", "month", "quarter", "year"]


class Aggregate(StrictConfig):
    agg: Literal["sum", "count", "count_distinct"]
    column: str | None = Field(None, description="Required for sum/count_distinct")
    filters: list[Predicate] = Field(default_factory=list, max_length=20)

    @model_validator(mode="after")
    def _check(self) -> Aggregate:
        if self.agg != "count" and not self.column:
            raise ValueError(f"'{self.agg}' needs a column")
        return self


class MetricSpec(StrictConfig):
    name: str = Field(min_length=1, max_length=80)
    kind: Literal["sum", "count", "count_distinct", "mean", "ratio"]
    column: str | None = None
    numerator: Aggregate | None = None
    denominator: Aggregate | None = None
    filters: list[Predicate] = Field(
        default_factory=list, max_length=20, description="Rows the metric is defined over"
    )
    unit: str | None = Field(None, max_length=64, description="Declared unit (never guessed)")
    proportion: bool = Field(
        False,
        description="Ratio of a subset count to its total (0–1): changes are also reported "
        "in percentage points",
    )
    direction: Literal["higher_is_better", "lower_is_better", "neutral"] = "neutral"

    @model_validator(mode="after")
    def _shape(self) -> MetricSpec:
        if self.kind == "ratio":
            if self.numerator is None or self.denominator is None:
                raise ValueError("a ratio metric needs numerator and denominator")
        elif self.numerator is not None or self.denominator is not None:
            raise ValueError("numerator/denominator are only used by ratio metrics")
        if self.kind in {"sum", "mean", "count_distinct"} and not self.column:
            raise ValueError(f"a {self.kind} metric needs a column")
        if self.proportion and self.kind != "ratio":
            raise ValueError("proportion applies to ratio metrics")
        return self

    @property
    def additive(self) -> bool:
        return self.kind in {"sum", "count"}

    @property
    def is_ratio(self) -> bool:
        return self.kind in {"mean", "ratio"}


def _numeric(schema: DatasetSchema, name: str) -> ColumnSchema:
    col = column_schema(schema, name)
    if col.logical_type not in NUMERIC_TYPES:
        raise EngineError(
            "invalid_variable",
            f"'{name}' is {col.logical_type.value}; it cannot be summed or averaged.",
            {"column": name},
        )
    return col


def filters_sql(schema: DatasetSchema, preds: list[Predicate]) -> str:
    if not preds:
        return "TRUE"
    try:
        return " AND ".join(f"({predicate_sql(schema, p, i)})" for i, p in enumerate(preds))
    except EngineError as exc:  # NodeError → keep code/message
        raise EngineError(exc.code, exc.message, exc.details) from exc


def _agg_sql(schema: DatasetSchema, a: Aggregate) -> str:
    cond = filters_sql(schema, a.filters)
    if a.agg == "count":
        if a.column is None:
            return f"count(*) FILTER (WHERE {cond})"
        column_schema(schema, a.column)
        return f"count({quote_ident(a.column)}) FILTER (WHERE {cond})"
    if a.column is None:  # guaranteed by the model validator
        raise EngineError("invalid_config", f"'{a.agg}' needs a column.")
    if a.agg == "count_distinct":
        column_schema(schema, a.column)
        return f"count(DISTINCT {quote_ident(a.column)}) FILTER (WHERE {cond})"
    col = _numeric(schema, a.column)
    q = quote_ident(col.name)
    if col.logical_type is LogicalType.FLOAT:
        cond = f"{cond} AND isfinite({q})"
    return f"sum({q}) FILTER (WHERE {cond})"


def metric_parts(schema: DatasetSchema, m: MetricSpec) -> tuple[str, str | None]:
    """(numerator SQL, denominator SQL or None)."""
    if m.kind == "ratio":
        if m.numerator is None or m.denominator is None:  # guaranteed by the validator
            raise EngineError("invalid_config", "A ratio needs numerator and denominator.")
        return _agg_sql(schema, m.numerator), _agg_sql(schema, m.denominator)
    if m.kind == "mean":
        if m.column is None:
            raise EngineError("invalid_config", "A mean metric needs a column.")
        col = _numeric(schema, m.column)
        q = quote_ident(col.name)
        finite = f"isfinite({q})" if col.logical_type is LogicalType.FLOAT else f"{q} IS NOT NULL"
        return (
            _agg_sql(schema, Aggregate(agg="sum", column=col.name)),
            f"count({q}) FILTER (WHERE {finite})",
        )
    return _agg_sql(schema, Aggregate(agg=m.kind, column=m.column)), None


def metric_unit(schema: DatasetSchema, m: MetricSpec) -> str | None:
    if m.unit:
        return m.unit
    if m.kind in {"sum", "mean"} and m.column:
        return column_schema(schema, m.column).unit
    if m.kind in {"count", "count_distinct"}:
        return "count"
    return None


def validate_metric(schema: DatasetSchema, m: MetricSpec) -> None:
    metric_parts(schema, m)
    filters_sql(schema, m.filters)


def exact(v: Any) -> Number | None:
    if v is None:
        return None
    if isinstance(v, float):
        return v
    return Decimal(v) if not isinstance(v, Decimal) else v


def ratio(num: Number | None, den: Number | None) -> float | None:
    if num is None or den is None or den == 0:
        return None
    return float(num) / float(den)


def out(v: Number | None) -> Any:
    """JSON value: exact decimals as strings, integral decimals as ints, floats as floats."""
    import math  # noqa: PLC0415

    if v is None:
        return None
    if isinstance(v, Decimal):
        if v.is_finite() and v == v.to_integral_value() and abs(v) <= 2**53 - 1:
            return int(v)
        return str(v)
    return v if math.isfinite(v) else None


def sub(a: Number | None, b: Number | None) -> Number | None:
    if a is None or b is None:
        return None
    if isinstance(a, Decimal) and isinstance(b, Decimal):
        return a - b
    return float(a) - float(b)


def pct_change(new: float | None, old: float | None) -> tuple[float | None, str | None]:
    if new is None or old is None:
        return None, "value undefined in one of the periods"
    if old == 0:
        return None, "percentage change is undefined when the previous value is 0"
    return 100.0 * (new - old) / abs(old), None


def time_bucket(col: ColumnSchema, grain: Grain) -> str:
    if col.logical_type not in TEMPORAL_TYPES:
        raise EngineError(
            "invalid_variable",
            f"'{col.name}' is {col.logical_type.value}; a date or timestamp column is needed.",
            {"column": col.name},
        )
    # ISO weeks start on Monday (DuckDB date_trunc('week')). TIMESTAMP_TZ is stored in UTC,
    # so periods are UTC periods.
    return f"CAST(date_trunc({quote_literal(grain)}, {quote_ident(col.name)}) AS DATE)"


def source(path: Path) -> str:
    return f"read_parquet({quote_literal(str(path))})"


def row_count(con: Any, path: Path) -> int:
    row = con.execute(f"SELECT count(*) FROM {source(path)}").fetchone()
    n = int(row[0]) if row else 0
    if n > MAX_ROWS:
        raise EngineError("too_many_rows", f"The input has {n:,} rows; the limit is {MAX_ROWS:,}.")
    return n


def aggregate(
    con: Any,
    path: Path,
    schema: DatasetSchema,
    m: MetricSpec,
    keys: list[tuple[str, str]],
    *,
    extra_where: str = "TRUE",
) -> list[tuple[Any, ...]]:
    """Rows of (*keys, n_rows, numerator, denominator) grouped by ``keys`` (alias, SQL)."""
    num, den = metric_parts(schema, m)
    where = f"({filters_sql(schema, m.filters)}) AND ({extra_where})"
    key_sql = ", ".join(f"{sql} AS {quote_ident(alias)}" for alias, sql in keys)
    select = f"{key_sql + ', ' if keys else ''}count(*), {num}, {den or 'NULL'}"
    group = f" GROUP BY {', '.join(str(i + 1) for i in range(len(keys)))}" if keys else ""
    rows: list[tuple[Any, ...]] = con.execute(
        f"SELECT {select} FROM {source(path)} WHERE {where}{group}"
    ).fetchall()
    return rows


def values_of(
    m: MetricSpec, n_rows: int, num: Any, den: Any
) -> tuple[Number | None, Number | None, float | Number | None, str | None]:
    """(numerator, denominator, metric value, undefined reason)."""
    n, d = exact(num), exact(den)
    if m.kind in {"count", "count_distinct"} and n is None:
        n = Decimal(0)
    if m.is_ratio:
        if d is None or d == 0:
            return n, d, None, "denominator is 0"
        return n, d, ratio(n, d), None
    if n is None:
        reason = "no rows" if n_rows == 0 else "no finite values to sum"
        return None, None, None, reason
    return n, None, n, None


__all__ = ["Aggregate", "MetricSpec", "Predicate"]
