"""Derive and aggregate nodes."""

from __future__ import annotations

from typing import Any, Literal

import duckdb
from pydantic import Field, model_validator

from axiom_engine.contracts.envelope import Notice
from axiom_engine.contracts.schema import (
    MAX_COLUMN_NAME_LENGTH,
    NUMERIC_TYPES,
    TEMPORAL_TYPES,
    ColumnSchema,
    DatasetSchema,
    LogicalType,
    duckdb_type,
    logical_from_duckdb,
    quote_ident,
)
from axiom_engine.contracts.workflow import PortType
from axiom_engine.execution.registry import RN, InferResult, NodeError, PortSpec, RelationalNode
from axiom_engine.nodes.common import StrictModel, get_column, make_schema
from axiom_engine.nodes.expr import compile_expression

TABLE_IN = (PortSpec("table", PortType.TABLE),)
_CLEAN_PHYSICAL = {
    "VARCHAR",
    "BIGINT",
    "INTEGER",
    "SMALLINT",
    "TINYINT",
    "DOUBLE",
    "FLOAT",
    "BOOLEAN",
    "DATE",
    "TIMESTAMP",
}


def _typed_empty(schema: DatasetSchema) -> str:
    cols = ", ".join(
        f"CAST(NULL AS {duckdb_type(c)}) AS {quote_ident(c.name)}" for c in schema.columns
    )
    return f"(SELECT {cols} LIMIT 0)"


# --- derive -------------------------------------------------------------------------------
class DeriveConfig(StrictModel):
    column: str = Field(min_length=1, max_length=MAX_COLUMN_NAME_LENGTH)
    expression: str = Field(min_length=1, max_length=2000)
    unit: str | None = Field(default=None, max_length=64, description="Declared unit of the result")
    replace: bool = Field(default=False, description="Allow overwriting an existing column")


class DeriveNode(RelationalNode):
    type = "transform.derive"
    title = "Derive column"
    category = "Columns"
    description = (
        "Adds (or replaces) a column computed by a safe expression: arithmetic, comparisons, "
        "and/or/not, if-else and an allowlist of functions. Division by zero yields null and is "
        "reported. Adding values with different units is rejected."
    )
    inputs = TABLE_IN
    config_model = DeriveConfig

    def _compiled(
        self, config: Any, schema: DatasetSchema
    ) -> tuple[str, ColumnSchema, list[Notice], list[str]]:
        compiled, unit = compile_expression(config.expression, schema)
        exists = any(c.name == config.column for c in schema.columns)
        if exists and not config.replace:
            raise NodeError(
                "column_exists",
                f"Column '{config.column}' already exists; enable replace to overwrite.",
                field="column",
            )
        try:
            with duckdb.connect() as con:  # type discovery only: empty typed relation, no data
                row = con.execute(
                    f"DESCRIBE SELECT {compiled.sql} AS v FROM {_typed_empty(schema)}"
                ).fetchone()
        except duckdb.Error as exc:
            msg = str(exc).splitlines()[0][:200]
            raise NodeError("invalid_expression", f"Type error: {msg}", field="expression") from exc
        physical = str(row[1]) if row else "VARCHAR"
        logical, precision, scale = logical_from_duckdb(physical)
        sql = compiled.sql
        warnings: list[Notice] = []
        base = physical.split("(")[0]
        if logical is LogicalType.STRING and base != "VARCHAR":
            sql = f"CAST({sql} AS VARCHAR)"
            warnings.append(
                Notice(
                    code="result_as_text",
                    message=f"Result type {physical} is stored as text.",
                    column=config.column,
                )
            )
        elif (
            logical is not LogicalType.DECIMAL
            and base not in _CLEAN_PHYSICAL
            and logical is not LogicalType.TIMESTAMP_TZ
        ):
            sql = f"CAST({sql} AS {'BIGINT' if logical is LogicalType.INTEGER else 'DOUBLE'})"
        declared = config.unit if config.unit is not None else unit
        if compiled.unit_ops and config.unit is None:
            warnings.append(
                Notice(
                    code="unit_dropped",
                    message=(
                        "Multiplication/division of unit-bearing values: declare the result unit "
                        "explicitly."
                    ),
                    column=config.column,
                )
            )
        try:
            col = ColumnSchema(
                name=config.column,
                logical_type=logical,
                precision=precision,
                scale=scale,
                unit=declared,
            )
        except ValueError as exc:
            raise NodeError(
                "invalid_column_name", str(exc).splitlines()[-1][:200], field="column"
            ) from exc
        return sql, col, warnings, compiled.divisors

    def infer(self, config: Any, inputs: dict[str, DatasetSchema]) -> InferResult:
        schema = inputs["table"]
        _, col, warnings, _ = self._compiled(config, schema)
        if any(c.name == config.column for c in schema.columns):
            cols = [col if c.name == config.column else c for c in schema.columns]
        else:
            cols = [*schema.columns, col]
        return InferResult(outputs={"table": make_schema(cols)}, warnings=warnings)

    def sql(self, config: Any, inputs: dict[str, str], schemas: dict[str, DatasetSchema]) -> str:
        sql, _, _, _ = self._compiled(config, schemas["table"])
        name = quote_ident(config.column)
        if any(c.name == config.column for c in schemas["table"].columns):
            return f"SELECT * REPLACE ({sql} AS {name}) FROM {inputs['table']}"
        return f"SELECT *, {sql} AS {name} FROM {inputs['table']}"

    def check(
        self,
        con: duckdb.DuckDBPyConnection,
        config: Any,
        views: dict[str, str],
        schemas: dict[str, DatasetSchema],
    ) -> tuple[dict[str, Any], list[Notice]]:
        sql, _, _, divisors = self._compiled(config, schemas["table"])
        diag: dict[str, Any] = {}
        warnings: list[Notice] = []
        if divisors:
            cond = " OR ".join(f"({d}) = 0" for d in divisors)
            row = con.execute(
                f"SELECT count(*) FILTER (WHERE {cond}) FROM {views['table']}"
            ).fetchone()
            zeros = int(row[0]) if row else 0
            diag["zero_denominator_rows"] = zeros
            if zeros:
                warnings.append(
                    Notice(
                        code="zero_denominator",
                        message=f"{zeros} row(s) divided by zero; the result is null (undefined).",
                        column=config.column,
                    )
                )
        row = con.execute(
            f"SELECT count(*) FILTER (WHERE ({sql}) IS NULL) FROM {views['table']}"
        ).fetchone()
        diag["null_results"] = int(row[0]) if row else 0
        return diag, warnings


# --- aggregate ------------------------------------------------------------------------------
AggFn = Literal[
    "count_rows", "count", "count_distinct", "sum", "mean", "median", "min", "max", "std"
]


class Aggregation(StrictModel):
    fn: AggFn
    column: str | None = None
    name: str = Field(min_length=1, max_length=MAX_COLUMN_NAME_LENGTH)

    @model_validator(mode="after")
    def _check(self) -> Aggregation:
        if (self.fn == "count_rows") != (self.column is None):
            raise ValueError("count_rows takes no column; every other function needs one")
        return self


class AggregateConfig(StrictModel):
    group_by: list[str] = Field(default_factory=list, max_length=20)
    aggregations: list[Aggregation] = Field(min_length=1, max_length=50)


class AggregateNode(RelationalNode):
    type = "transform.aggregate"
    title = "Group & aggregate"
    category = "Shape"
    description = (
        "Groups rows and computes aggregates. Nulls form their own group. sum/mean/median/std/"
        "min/max ignore nulls (and NaN for mean/median/std); count counts non-null values; "
        "std is the sample standard deviation (n-1); median uses linear interpolation. Integer "
        "sums that overflow 64 bits fail. Units carry over except for counts."
    )
    inputs = TABLE_IN
    config_model = AggregateConfig

    def _plan(self, config: Any, schema: DatasetSchema) -> list[tuple[str, ColumnSchema]]:
        out: list[tuple[str, ColumnSchema]] = []
        for g in config.group_by:
            col = get_column(schema, g)
            out.append((quote_ident(g), col))
        for a in config.aggregations:
            if a.fn == "count_rows":
                out.append(
                    ("count(*)", ColumnSchema(name=a.name, logical_type=LogicalType.INTEGER))
                )
                continue
            assert a.column is not None  # noqa: S101 - enforced by Aggregation validator
            col = get_column(schema, a.column)
            q = quote_ident(a.column)
            lt = col.logical_type
            if a.fn in ("count", "count_distinct"):
                expr = f"count({q})" if a.fn == "count" else f"count(DISTINCT {q})"
                out.append((expr, ColumnSchema(name=a.name, logical_type=LogicalType.INTEGER)))
                continue
            if a.fn in ("min", "max"):
                if lt is LogicalType.BOOLEAN:
                    raise NodeError(
                        "invalid_aggregation",
                        f"{a.fn} is not defined for boolean column '{a.column}'.",
                    )
                out.append(
                    (
                        f"{a.fn}({q})",
                        ColumnSchema.model_validate(
                            {**col.model_dump(), "name": a.name, "source_index": None}
                        ),
                    )
                )
                continue
            if lt not in NUMERIC_TYPES:
                raise NodeError(
                    "invalid_aggregation", f"{a.fn} needs a numeric column ('{a.column}')."
                )
            if a.fn == "sum":
                if lt is LogicalType.INTEGER:
                    expr, res = (
                        f"CAST(sum({q}) AS BIGINT)",
                        ColumnSchema(name=a.name, logical_type=LogicalType.INTEGER, unit=col.unit),
                    )
                elif lt is LogicalType.DECIMAL:
                    expr = f"CAST(sum({q}) AS DECIMAL(38,{col.scale}))"
                    res = ColumnSchema(
                        name=a.name,
                        logical_type=LogicalType.DECIMAL,
                        precision=38,
                        scale=col.scale,
                        unit=col.unit,
                    )
                else:
                    expr, res = (
                        f"sum({q}) FILTER (WHERE NOT isnan({q}))",
                        ColumnSchema(name=a.name, logical_type=LogicalType.FLOAT, unit=col.unit),
                    )
                out.append((expr, res))
                continue
            x = f"CAST({q} AS DOUBLE)"
            finite = f"isfinite({x})"
            fn = {
                "mean": f"avg({x})",
                "median": f"quantile_cont({x}, 0.5)",
                "std": f"stddev_samp({x})",
            }[a.fn]
            out.append(
                (
                    f"{fn} FILTER (WHERE {finite})",
                    ColumnSchema(name=a.name, logical_type=LogicalType.FLOAT, unit=col.unit),
                )
            )
        return out

    def infer(self, config: Any, inputs: dict[str, DatasetSchema]) -> InferResult:
        cols = [c for _, c in self._plan(config, inputs["table"])]
        for c in cols:
            if c.logical_type in TEMPORAL_TYPES:
                pass
        return InferResult(outputs={"table": make_schema(cols)})

    def sql(self, config: Any, inputs: dict[str, str], schemas: dict[str, DatasetSchema]) -> str:
        plan = self._plan(config, schemas["table"])
        select = ", ".join(f"{e} AS {quote_ident(c.name)}" for e, c in plan)
        if not config.group_by:
            return f"SELECT {select}, 1 AS {RN} FROM {inputs['table']}"
        keys = ", ".join(quote_ident(g) for g in config.group_by)
        order = ", ".join(f"{quote_ident(g)} ASC NULLS LAST" for g in config.group_by)
        return (
            f"SELECT *, row_number() OVER (ORDER BY {order}) AS {RN} FROM "
            f"(SELECT {select} FROM {inputs['table']} GROUP BY {keys})"
        )

    def check(
        self,
        con: duckdb.DuckDBPyConnection,
        config: Any,
        views: dict[str, str],
        schemas: dict[str, DatasetSchema],
    ) -> tuple[dict[str, Any], list[Notice]]:
        if not config.group_by:
            return {"groups": 1}, []
        keys = ", ".join(quote_ident(g) for g in config.group_by)
        row = con.execute(
            f"SELECT count(*) FROM (SELECT DISTINCT {keys} FROM {views['table']})"
        ).fetchone()
        nulls = " OR ".join(f"{quote_ident(g)} IS NULL" for g in config.group_by)
        nrow = con.execute(f"SELECT count(*) FROM {views['table']} WHERE {nulls}").fetchone()
        null_rows = int(nrow[0]) if nrow else 0
        warnings = (
            [
                Notice(
                    code="null_group",
                    message=f"{null_rows} row(s) have a null group key and form their own group.",
                )
            ]
            if null_rows
            else []
        )
        return {
            "groups": int(row[0]) if row else 0,
            "rows_with_null_group_key": null_rows,
        }, warnings
