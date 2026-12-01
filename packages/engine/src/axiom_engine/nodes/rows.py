"""Row nodes: transform.filter, transform.missing, transform.deduplicate, transform.sort."""

from __future__ import annotations

from enum import StrEnum
from typing import Any, Literal

import duckdb
from pydantic import Field, JsonValue, model_validator

from axiom_engine.contracts.envelope import Notice
from axiom_engine.contracts.schema import (
    NUMERIC_TYPES,
    DatasetSchema,
    LogicalType,
    duckdb_type,
    quote_ident,
)
from axiom_engine.contracts.workflow import PortType
from axiom_engine.execution.registry import RN, InferResult, NodeError, PortSpec, RelationalNode
from axiom_engine.nodes.common import StrictModel, get_column, literal

TABLE_IN = (PortSpec("table", PortType.TABLE),)


# --- filter -------------------------------------------------------------------------------
class Op(StrEnum):
    EQ = "eq"
    NE = "ne"
    LT = "lt"
    LTE = "lte"
    GT = "gt"
    GTE = "gte"
    BETWEEN = "between"
    IN = "in"
    NOT_IN = "not_in"
    IS_NULL = "is_null"
    NOT_NULL = "not_null"
    CONTAINS = "contains"
    STARTS_WITH = "starts_with"
    ENDS_WITH = "ends_with"


_CMP = {Op.EQ: "=", Op.NE: "<>", Op.LT: "<", Op.LTE: "<=", Op.GT: ">", Op.GTE: ">="}
_TEXT_OPS = {Op.CONTAINS: "contains", Op.STARTS_WITH: "starts_with", Op.ENDS_WITH: "ends_with"}


class Predicate(StrictModel):
    column: str
    op: Op
    value: JsonValue = None
    values: list[JsonValue] | None = Field(default=None, max_length=1000)

    @model_validator(mode="after")
    def _shape(self) -> Predicate:
        if self.op in (Op.IN, Op.NOT_IN) and not self.values:
            raise ValueError(f"{self.op.value} needs a non-empty 'values' list")
        if self.op is Op.BETWEEN and (self.values is None or len(self.values) != 2):
            raise ValueError("between needs 'values': [low, high]")
        return self


class FilterConfig(StrictModel):
    predicates: list[Predicate] = Field(min_length=1, max_length=50)
    combine: Literal["and", "or"] = "and"


def predicate_sql(schema: DatasetSchema, p: Predicate, i: int) -> str:
    col = get_column(schema, p.column)
    q = quote_ident(col.name)
    field = f"predicates.{i}"
    if p.op is Op.IS_NULL:
        return f"{q} IS NULL"
    if p.op is Op.NOT_NULL:
        return f"{q} IS NOT NULL"
    if p.op in _TEXT_OPS:
        if col.logical_type is not LogicalType.STRING:
            raise NodeError(
                "invalid_operator", f"'{p.op.value}' applies to text columns only.", field=field
            )
        return f"{_TEXT_OPS[p.op]}({q}, {literal(col, p.value, field=field)})"
    if col.logical_type is LogicalType.BOOLEAN and p.op not in (Op.EQ, Op.NE, Op.IN, Op.NOT_IN):
        raise NodeError("invalid_operator", "Boolean columns support equality only.", field=field)
    if p.op in _CMP:
        return f"{q} {_CMP[p.op]} {literal(col, p.value, field=field)}"
    values = p.values or []
    if p.op is Op.BETWEEN:
        low, high = literal(col, values[0], field=field), literal(col, values[1], field=field)
        return f"{q} BETWEEN {low} AND {high}"
    items = ", ".join(literal(col, v, field=field) for v in values)
    return f"{q} {'IN' if p.op is Op.IN else 'NOT IN'} ({items})"


class FilterNode(RelationalNode):
    type = "transform.filter"
    title = "Filter rows"
    category = "Rows"
    description = (
        "Keeps rows matching typed predicates. SQL null semantics apply: a comparison with a "
        "null value is not true, so such rows are removed (use is_null/not_null explicitly)."
    )
    inputs = TABLE_IN
    config_model = FilterConfig

    def infer(self, config: Any, inputs: dict[str, DatasetSchema]) -> InferResult:
        for i, p in enumerate(config.predicates):
            predicate_sql(inputs["table"], p, i)
        return InferResult(outputs={"table": inputs["table"]})

    def _where(self, config: Any, schema: DatasetSchema) -> str:
        joiner = " AND " if config.combine == "and" else " OR "
        return joiner.join(
            f"({predicate_sql(schema, p, i)})" for i, p in enumerate(config.predicates)
        )

    def sql(self, config: Any, inputs: dict[str, str], schemas: dict[str, DatasetSchema]) -> str:
        return f"SELECT * FROM {inputs['table']} WHERE {self._where(config, schemas['table'])}"

    def check(
        self,
        con: duckdb.DuckDBPyConnection,
        config: Any,
        views: dict[str, str],
        schemas: dict[str, DatasetSchema],
    ) -> tuple[dict[str, Any], list[Notice]]:
        where = self._where(config, schemas["table"])
        row = con.execute(
            f"SELECT count(*), count(*) FILTER (WHERE {where}), "
            f"count(*) FILTER (WHERE ({where}) IS NULL) FROM {views['table']}"
        ).fetchone() or (0, 0, 0)
        total, kept, unknown = (int(v) for v in row)
        diag = {
            "rows_kept": kept,
            "rows_removed": total - kept,
            "rows_removed_due_to_nulls": unknown,
        }
        warnings = []
        if unknown:
            warnings.append(
                Notice(
                    code="null_comparisons",
                    message=(
                        f"{unknown} row(s) were removed because a predicate compared a null value."
                    ),
                )
            )
        return diag, warnings


# --- missing data ---------------------------------------------------------------------------
class MissingConfig(StrictModel):
    action: Literal["drop_rows", "fill_value", "fill_mean", "fill_median"]
    columns: list[str] = Field(min_length=1, max_length=500)
    value: JsonValue = Field(default=None, description="fill_value only")

    @model_validator(mode="after")
    def _check(self) -> MissingConfig:
        if self.action == "fill_value" and self.value is None:
            raise ValueError("fill_value needs a value")
        if self.action != "fill_value" and self.value is not None:
            raise ValueError("value is only used by fill_value")
        return self


class MissingNode(RelationalNode):
    type = "transform.missing"
    title = "Handle missing values"
    category = "Rows"
    description = (
        "Drops rows with nulls in the listed columns, or fills nulls with a constant, the mean "
        "(finite values; float/decimal columns) or the median (integer columns use the lower "
        "median, an observed value). Fill statistics are computed from this node's input. NaN is "
        "not null and is not filled."
    )
    inputs = TABLE_IN
    config_model = MissingConfig

    def infer(self, config: Any, inputs: dict[str, DatasetSchema]) -> InferResult:
        schema = inputs["table"]
        for name in config.columns:
            col = get_column(schema, name)
            if config.action == "fill_value":
                literal(col, config.value, field="value")
            if config.action == "fill_mean" and col.logical_type not in (
                LogicalType.FLOAT,
                LogicalType.DECIMAL,
            ):
                raise NodeError(
                    "invalid_config", f"fill_mean needs a float or decimal column ('{name}')."
                )
            if config.action == "fill_median" and col.logical_type not in NUMERIC_TYPES:
                raise NodeError("invalid_config", f"fill_median needs a numeric column ('{name}').")
        return InferResult(outputs={"table": schema})

    def _fill_expr(self, config: Any, schema: DatasetSchema, name: str) -> str:
        col = get_column(schema, name)
        q = quote_ident(name)
        target = duckdb_type(col)
        if config.action == "fill_value":
            return f"coalesce({q}, {literal(col, config.value)})"
        x = f"CAST({q} AS DOUBLE)"
        finite = f"{q} IS NOT NULL AND isfinite({x})"
        if config.action == "fill_mean":
            stat = f"avg({x}) FILTER (WHERE {finite}) OVER ()"
        elif col.logical_type is LogicalType.INTEGER:
            stat = f"quantile_disc({q}, 0.5) OVER ()"
        else:
            stat = f"quantile_cont({x}, 0.5) FILTER (WHERE {finite}) OVER ()"
        return f"coalesce({q}, CAST({stat} AS {target}))"

    def sql(self, config: Any, inputs: dict[str, str], schemas: dict[str, DatasetSchema]) -> str:
        schema = schemas["table"]
        if config.action == "drop_rows":
            cond = " AND ".join(f"{quote_ident(c)} IS NOT NULL" for c in config.columns)
            return f"SELECT * FROM {inputs['table']} WHERE {cond}"
        parts = ", ".join(
            f"{self._fill_expr(config, schema, c)} AS {quote_ident(c)}" for c in config.columns
        )
        return f"SELECT * REPLACE ({parts}) FROM {inputs['table']}"

    def check(
        self,
        con: duckdb.DuckDBPyConnection,
        config: Any,
        views: dict[str, str],
        schemas: dict[str, DatasetSchema],
    ) -> tuple[dict[str, Any], list[Notice]]:
        nulls = ", ".join(
            f"count(*) FILTER (WHERE {quote_ident(c)} IS NULL)" for c in config.columns
        )
        row = con.execute(f"SELECT count(*), {nulls} FROM {views['table']}").fetchone() or ()
        counts = {c: int(v) for c, v in zip(config.columns, row[1:], strict=True)}
        diag: dict[str, Any] = {"nulls_by_column": counts}
        warnings: list[Notice] = []
        if config.action == "drop_rows":
            cond = " OR ".join(f"{quote_ident(c)} IS NULL" for c in config.columns)
            dropped = con.execute(f"SELECT count(*) FROM {views['table']} WHERE {cond}").fetchone()
            diag["rows_dropped"] = int(dropped[0]) if dropped else 0
        else:
            schema = schemas["table"]
            stats: list[str | None] = []
            for c in config.columns:
                expr = self._fill_expr(config, schema, c)
                r = con.execute(
                    f"SELECT any_value(f) FROM (SELECT {quote_ident(c)} AS v, {expr} AS f FROM "
                    f"{views['table']}) WHERE v IS NULL"
                ).fetchone()
                stats.append(None if r is None or r[0] is None else str(r[0]))
            diag["filled_by_column"] = counts
            diag["fill_value_by_column"] = dict(zip(config.columns, stats, strict=True))
            for c, v in zip(config.columns, stats, strict=True):
                if counts[c] and v is None:
                    warnings.append(
                        Notice(
                            code="fill_undefined",
                            message="No fill value could be computed; nulls remain.",
                            column=c,
                        )
                    )
        return diag, warnings


# --- deduplicate ------------------------------------------------------------------------------
class DedupeConfig(StrictModel):
    keys: list[str] | None = Field(default=None, max_length=500, description="None = all columns")
    keep: Literal["first", "last"] = "first"


class DedupeNode(RelationalNode):
    type = "transform.deduplicate"
    title = "Remove duplicates"
    category = "Rows"
    description = (
        "Keeps one row per key (or per fully identical row), the first or last in current row "
        "order. Nulls compare equal for this purpose."
    )
    inputs = TABLE_IN
    config_model = DedupeConfig

    def infer(self, config: Any, inputs: dict[str, DatasetSchema]) -> InferResult:
        for k in config.keys or []:
            get_column(inputs["table"], k)
        return InferResult(outputs={"table": inputs["table"]})

    def sql(self, config: Any, inputs: dict[str, str], schemas: dict[str, DatasetSchema]) -> str:
        keys = config.keys or [c.name for c in schemas["table"].columns]
        part = ", ".join(quote_ident(k) for k in keys)
        direction = "ASC" if config.keep == "first" else "DESC"
        return (
            f"SELECT * EXCLUDE (__axiom_k) FROM (SELECT *, row_number() OVER "
            f"(PARTITION BY {part} ORDER BY {RN} {direction}) AS __axiom_k FROM {inputs['table']}) "
            "WHERE __axiom_k = 1"
        )


# --- sort ---------------------------------------------------------------------------------------
class SortKey(StrictModel):
    column: str
    descending: bool = False
    nulls: Literal["first", "last"] = "last"


class SortConfig(StrictModel):
    keys: list[SortKey] = Field(min_length=1, max_length=20)


class SortNode(RelationalNode):
    type = "transform.sort"
    title = "Sort rows"
    category = "Rows"
    description = "Orders rows by keys; ties keep their previous order (stable)."
    inputs = TABLE_IN
    config_model = SortConfig

    def infer(self, config: Any, inputs: dict[str, DatasetSchema]) -> InferResult:
        for k in config.keys:
            get_column(inputs["table"], k.column)
        return InferResult(outputs={"table": inputs["table"]})

    def sql(self, config: Any, inputs: dict[str, str], schemas: dict[str, DatasetSchema]) -> str:
        order = ", ".join(
            f"{quote_ident(k.column)} {'DESC' if k.descending else 'ASC'} NULLS {k.nulls.upper()}"
            for k in config.keys
        )
        return (
            f"SELECT * REPLACE (row_number() OVER (ORDER BY {order}, {RN}) AS {RN}) "
            f"FROM {inputs['table']}"
        )
