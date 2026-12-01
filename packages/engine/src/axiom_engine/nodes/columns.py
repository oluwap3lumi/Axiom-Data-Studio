"""Source and column nodes: dataset.source, transform.select/drop/rename/cast."""

from __future__ import annotations

from typing import Any, Literal

import duckdb
from pydantic import Field, model_validator

from axiom_engine.contracts.envelope import Notice
from axiom_engine.contracts.schema import (
    MAX_COLUMN_NAME_LENGTH,
    MAX_DECIMAL_PRECISION,
    ColumnSchema,
    DatasetSchema,
    LogicalType,
    duckdb_type,
    quote_ident,
)
from axiom_engine.contracts.workflow import PortType
from axiom_engine.execution.registry import (
    RN,
    InferResult,
    NodeContext,
    NodeDefinition,
    NodeError,
    NodeOutcome,
    PortSpec,
    RelationalNode,
    TableInput,
)
from axiom_engine.nodes.common import UUID_RE, StrictModel, get_column, make_schema

TABLE_IN = (PortSpec("table", PortType.TABLE),)


# --- source ----------------------------------------------------------------------------
class SourceConfig(StrictModel):
    dataset_version_id: str | None = Field(default=None, pattern=UUID_RE)
    dataset_id: str | None = Field(default=None, pattern=UUID_RE)
    version_policy: Literal["pinned", "latest"] = "pinned"

    @model_validator(mode="after")
    def _check(self) -> SourceConfig:
        if self.version_policy == "pinned" and self.dataset_version_id is None:
            raise ValueError("a pinned source needs dataset_version_id")
        if self.version_policy == "latest" and self.dataset_id is None:
            raise ValueError("a 'latest' source needs dataset_id")
        return self


class SourceNode(NodeDefinition):
    type = "dataset.source"
    title = "Dataset"
    category = "Sources"
    description = (
        "Reads an immutable dataset version. 'latest' is resolved to an exact version once, "
        "when a run is submitted."
    )
    outputs = (PortSpec("table", PortType.TABLE),)
    config_model = SourceConfig
    cacheable = False  # no work to cache; downstream keys use the snapshot digest
    sql_exportable = True

    def infer(self, config: Any, inputs: dict[str, DatasetSchema]) -> InferResult:
        return InferResult(outputs={"table": inputs["__source__"]})

    def execute(self, nctx: NodeContext, config: Any, inputs: dict[str, TableInput]) -> NodeOutcome:
        if not config.dataset_version_id:
            raise NodeError(
                "unresolved_source", "The source version was not resolved before the run."
            )
        ref = nctx.resolve_dataset_version(config.dataset_version_id)
        return NodeOutcome(
            outputs=[ref.model_copy(update={"port": "table"})],
            diagnostics={"dataset_version_id": config.dataset_version_id, "digest": ref.digest},
            rows_out=ref.row_count,
        )


# --- select / drop ------------------------------------------------------------------------
class ColumnsConfig(StrictModel):
    columns: list[str] = Field(min_length=1, max_length=2000)

    @model_validator(mode="after")
    def _unique(self) -> ColumnsConfig:
        if len(set(self.columns)) != len(self.columns):
            raise ValueError("columns must be distinct")
        return self


class SelectNode(RelationalNode):
    type = "transform.select"
    title = "Select columns"
    category = "Columns"
    description = "Keeps the listed columns in the given order."
    inputs = TABLE_IN
    config_model = ColumnsConfig

    def infer(self, config: Any, inputs: dict[str, DatasetSchema]) -> InferResult:
        schema = inputs["table"]
        return InferResult(
            outputs={"table": make_schema([get_column(schema, c) for c in config.columns])}
        )

    def sql(self, config: Any, inputs: dict[str, str], schemas: dict[str, DatasetSchema]) -> str:
        cols = ", ".join(quote_ident(c) for c in config.columns)
        return f"SELECT {cols}, {RN} FROM {inputs['table']}"


class DropNode(RelationalNode):
    type = "transform.drop"
    title = "Drop columns"
    category = "Columns"
    description = "Removes the listed columns."
    inputs = TABLE_IN
    config_model = ColumnsConfig

    def infer(self, config: Any, inputs: dict[str, DatasetSchema]) -> InferResult:
        schema = inputs["table"]
        for c in config.columns:
            get_column(schema, c)
        kept = [c for c in schema.columns if c.name not in set(config.columns)]
        if not kept:
            raise NodeError("no_columns_left", "Dropping these columns would leave no columns.")
        return InferResult(outputs={"table": make_schema(kept)})

    def sql(self, config: Any, inputs: dict[str, str], schemas: dict[str, DatasetSchema]) -> str:
        cols = ", ".join(quote_ident(c) for c in config.columns)
        return f"SELECT * EXCLUDE ({cols}) FROM {inputs['table']}"


# --- rename -----------------------------------------------------------------------------
class RenamePair(StrictModel):
    source: str = Field(min_length=1, max_length=MAX_COLUMN_NAME_LENGTH)
    target: str = Field(min_length=1, max_length=MAX_COLUMN_NAME_LENGTH)


class RenameConfig(StrictModel):
    renames: list[RenamePair] = Field(min_length=1, max_length=2000)


class RenameNode(RelationalNode):
    type = "transform.rename"
    title = "Rename columns"
    category = "Columns"
    description = "Renames columns; order and types are unchanged."
    inputs = TABLE_IN
    config_model = RenameConfig

    def _mapping(self, config: Any, schema: DatasetSchema) -> dict[str, str]:
        mapping: dict[str, str] = {}
        for pair in config.renames:
            get_column(schema, pair.source)
            if pair.source in mapping:
                raise NodeError("invalid_config", f"Column '{pair.source}' is renamed twice.")
            mapping[pair.source] = pair.target
        return mapping

    def infer(self, config: Any, inputs: dict[str, DatasetSchema]) -> InferResult:
        schema = inputs["table"]
        mapping = self._mapping(config, schema)
        cols: list[ColumnSchema] = []
        for c in schema.columns:
            name = mapping.get(c.name, c.name)
            try:
                cols.append(ColumnSchema.model_validate({**c.model_dump(), "name": name}))
            except ValueError as exc:
                raise NodeError(
                    "invalid_column_name", f"'{name}' is not a valid column name."
                ) from exc
        return InferResult(outputs={"table": make_schema(cols)})

    def sql(self, config: Any, inputs: dict[str, str], schemas: dict[str, DatasetSchema]) -> str:
        mapping = self._mapping(config, schemas["table"])
        parts = [
            f"{quote_ident(c.name)} AS {quote_ident(mapping.get(c.name, c.name))}"
            for c in schemas["table"].columns
        ]
        return f"SELECT {', '.join(parts)}, {RN} FROM {inputs['table']}"


# --- cast -------------------------------------------------------------------------------
class CastSpec(StrictModel):
    column: str
    logical_type: LogicalType
    precision: int | None = Field(default=None, ge=1, le=MAX_DECIMAL_PRECISION)
    scale: int | None = Field(default=None, ge=0, le=MAX_DECIMAL_PRECISION)


class CastConfig(StrictModel):
    casts: list[CastSpec] = Field(min_length=1, max_length=500)
    on_error: Literal["fail", "null"] = Field(
        default="fail",
        description="fail: any unconvertible value fails the node; null: set to null and report",
    )


class CastNode(RelationalNode):
    type = "transform.cast"
    title = "Change column types"
    category = "Columns"
    description = (
        "Converts columns to new logical types. Unconvertible values fail the node or become "
        "reported nulls."
    )
    inputs = TABLE_IN
    config_model = CastConfig

    def _targets(self, config: Any, schema: DatasetSchema) -> dict[str, ColumnSchema]:
        out: dict[str, ColumnSchema] = {}
        for spec in config.casts:
            col = get_column(schema, spec.column)
            try:
                out[spec.column] = ColumnSchema(
                    name=col.name,
                    logical_type=spec.logical_type,
                    precision=spec.precision,
                    scale=spec.scale,
                    unit=col.unit,
                    source_index=col.source_index,
                )
            except ValueError as exc:
                raise NodeError(
                    "invalid_config", str(exc).splitlines()[-1][:200], field="casts"
                ) from exc
        return out

    def infer(self, config: Any, inputs: dict[str, DatasetSchema]) -> InferResult:
        schema = inputs["table"]
        targets = self._targets(config, schema)
        return InferResult(
            outputs={"table": make_schema([targets.get(c.name, c) for c in schema.columns])}
        )

    def _expr(self, name: str, target: ColumnSchema) -> str:
        return f"TRY_CAST({quote_ident(name)} AS {duckdb_type(target)})"

    def sql(self, config: Any, inputs: dict[str, str], schemas: dict[str, DatasetSchema]) -> str:
        targets = self._targets(config, schemas["table"])
        parts = ", ".join(f"{self._expr(n, t)} AS {quote_ident(n)}" for n, t in targets.items())
        return f"SELECT * REPLACE ({parts}) FROM {inputs['table']}"

    def check(
        self,
        con: duckdb.DuckDBPyConnection,
        config: Any,
        views: dict[str, str],
        schemas: dict[str, DatasetSchema],
    ) -> tuple[dict[str, Any], list[Notice]]:
        targets = self._targets(config, schemas["table"])
        aggs = ", ".join(
            f"count(*) FILTER (WHERE {quote_ident(n)} IS NOT NULL AND {self._expr(n, t)} IS NULL)"
            for n, t in targets.items()
        )
        row = con.execute(f"SELECT {aggs} FROM {views['table']}").fetchone() or ()
        failures = {n: int(v) for n, v in zip(targets, row, strict=True) if v}
        if failures and config.on_error == "fail":
            raise NodeError(
                "cast_failed",
                f"{sum(failures.values())} value(s) could not be converted.",
                details={"failures_by_column": failures},
            )
        warnings = [
            Notice(
                code="cast_nulled",
                message=f"{n} value(s) could not be converted and were set to null.",
                column=c,
            )
            for c, n in failures.items()
        ]
        return {"unconvertible_by_column": failures}, warnings

    def sql_export_blockers(self, config: Any) -> list[str]:
        if config.on_error == "fail":
            return [
                "cast with on_error='fail' cannot be enforced in plain SQL (use on_error='null')"
            ]
        return []
