"""Typed node registry.

A node definition declares a stable ``type``/``version``, typed ports, a Pydantic config
model, schema inference (``infer``) used for validation and the UI, and ``execute``.
Relational nodes implement a single ``sql`` builder that is used both for execution and
for the SQL emitter, so the two can never drift apart. Built-in nodes only.

Row order is deterministic: every table relation seen by ``sql`` carries the hidden
column ``__axiom_rn`` and every node's SQL must output it; materialisation orders by it.
"""

from __future__ import annotations

import builtins
import time
from abc import ABC, abstractmethod
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, ClassVar

import duckdb
from pydantic import BaseModel, ValidationError

from axiom_engine.contracts.envelope import Notice
from axiom_engine.contracts.schema import DatasetSchema, quote_ident, quote_literal
from axiom_engine.contracts.workflow import NodeTypeInfo, OutputRef, PortInfo, PortType
from axiom_engine.errors import EngineError
from axiom_engine.execution.context import ExecutionContext

RN = "__axiom_rn"
PARQUET = "application/vnd.apache.parquet"


class NodeError(EngineError):
    """Invalid configuration/inputs (validation) or a failed check (execution)."""

    def __init__(
        self,
        code: str,
        message: str,
        *,
        field: str | None = None,
        details: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(code, message, details)
        self.field = field


@dataclass(frozen=True)
class PortSpec:
    name: str
    port_type: PortType
    required: bool = True
    description: str = ""


@dataclass
class InferResult:
    outputs: dict[str, DatasetSchema]
    warnings: list[Notice] = field(default_factory=list)


@dataclass
class TableInput:
    ref: OutputRef
    path: Path
    schema: DatasetSchema


@dataclass
class ProducedOutput:
    port: str
    port_type: PortType
    path: Path
    media_type: str
    schema: DatasetSchema | None = None
    row_count: int | None = None


@dataclass
class NodeOutcome:
    outputs: list[ProducedOutput | OutputRef]
    diagnostics: dict[str, Any] = field(default_factory=dict)
    warnings: list[Notice] = field(default_factory=list)
    rows_out: int | None = None
    # A node can fail *after* producing evidence (e.g. a quality gate): outputs are committed
    # and recorded, then the run stops (fail-fast).
    failure: NodeError | None = None


@dataclass
class NodeContext:
    node_id: str
    exec_ctx: ExecutionContext
    work_dir: Path
    resolve_dataset_version: Callable[[str], OutputRef]
    resolve_locator: Callable[[str], Path]
    run_id: str | None = None


def parse_config(model: type[BaseModel], raw: dict[str, Any]) -> BaseModel:
    try:
        return model.model_validate(raw)
    except ValidationError as exc:
        first = exc.errors()[0]
        loc = ".".join(str(p) for p in first.get("loc", ()))
        raise NodeError(
            "invalid_config",
            f"Invalid configuration: {first.get('msg', 'invalid value')}",
            field=loc or None,
        ) from exc


def require_columns(schema: DatasetSchema, names: list[str], port: str = "table") -> None:
    known = {c.name for c in schema.columns}
    for name in names:
        if name not in known:
            raise NodeError(
                "unknown_column",
                f"Column '{name}' does not exist on input '{port}'.",
                details={"column": name},
            )


class NodeDefinition(ABC):
    type: ClassVar[str]
    version: ClassVar[int] = 1
    title: ClassVar[str]
    category: ClassVar[str]
    description: ClassVar[str]
    inputs: ClassVar[tuple[PortSpec, ...]] = ()
    outputs: ClassVar[tuple[PortSpec, ...]] = ()
    config_model: ClassVar[builtins.type[BaseModel]]
    cacheable: ClassVar[bool] = True
    side_effect: ClassVar[bool] = False
    sql_exportable: ClassVar[bool] = False

    def parse(self, raw: dict[str, Any]) -> BaseModel:
        return parse_config(self.config_model, raw)

    @abstractmethod
    def infer(self, config: Any, inputs: dict[str, DatasetSchema]) -> InferResult: ...

    @abstractmethod
    def execute(
        self, nctx: NodeContext, config: Any, inputs: dict[str, TableInput]
    ) -> NodeOutcome: ...

    def describe(self) -> NodeTypeInfo:
        return NodeTypeInfo(
            type=self.type,
            version=self.version,
            title=self.title,
            category=self.category,
            description=self.description,
            inputs=[
                PortInfo(
                    name=p.name,
                    port_type=p.port_type,
                    required=p.required,
                    description=p.description,
                )
                for p in self.inputs
            ],
            outputs=[
                PortInfo(
                    name=p.name,
                    port_type=p.port_type,
                    required=p.required,
                    description=p.description,
                )
                for p in self.outputs
            ],
            config_schema=self.config_model.model_json_schema(),
            cacheable=self.cacheable,
            side_effect=self.side_effect,
            sql_exportable=self.sql_exportable,
        )


def input_view_sql(path: Path) -> str:
    return (
        f"SELECT * EXCLUDE (file_row_number), file_row_number AS {RN} "
        f"FROM read_parquet({quote_literal(str(path))}, file_row_number=true)"
    )


class RelationalNode(NodeDefinition):
    """Table-in/table-out node defined by one SQL builder."""

    outputs: ClassVar[tuple[PortSpec, ...]] = (PortSpec("table", PortType.TABLE),)
    sql_exportable: ClassVar[bool] = True

    @abstractmethod
    def sql(self, config: Any, inputs: dict[str, str], schemas: dict[str, DatasetSchema]) -> str:
        """SELECT over input relations (port -> relation name); must output ``__axiom_rn``."""

    def sql_export_blockers(self, config: Any) -> list[str]:
        """Reasons this configuration cannot be represented faithfully in emitted SQL."""
        return []

    def check(
        self,
        con: duckdb.DuckDBPyConnection,
        config: Any,
        views: dict[str, str],
        schemas: dict[str, DatasetSchema],
    ) -> tuple[dict[str, Any], list[Notice]]:
        """Pre-materialisation diagnostics/guards. May raise NodeError to fail the node."""
        return {}, []

    def execute(self, nctx: NodeContext, config: Any, inputs: dict[str, TableInput]) -> NodeOutcome:
        schemas = {p: t.schema for p, t in inputs.items()}
        out_schema = self.infer(config, schemas).outputs["table"]
        out = nctx.work_dir / "table.parquet"
        with nctx.exec_ctx.connect() as con:
            con.execute("SET TimeZone = 'UTC'")
            views: dict[str, str] = {}
            rows_in: dict[str, int] = {}
            for port, table in inputs.items():
                view = f"in_{port}"
                con.execute(f"CREATE VIEW {view} AS {input_view_sql(table.path)}")
                views[port] = view
                rows_in[port] = table.ref.row_count or 0
            diagnostics, warnings = self.check(con, config, views, schemas)
            nctx.exec_ctx.check_cancelled()
            cols = ", ".join(quote_ident(c.name) for c in out_schema.columns)
            started = time.perf_counter()
            con.execute(
                f"COPY (SELECT {cols} FROM ({self.sql(config, views, schemas)}) AS q ORDER BY "
                f"{RN}) "
                f"TO {quote_literal(str(out))} (FORMAT parquet, COMPRESSION zstd)"
            )
            diagnostics["materialise_ms"] = int((time.perf_counter() - started) * 1000)
            row = con.execute(
                f"SELECT count(*) FROM read_parquet({quote_literal(str(out))})"
            ).fetchone()
        rows_out = int(row[0]) if row else 0
        diagnostics.setdefault("rows_in", rows_in)
        diagnostics["rows_out"] = rows_out
        return NodeOutcome(
            outputs=[ProducedOutput("table", PortType.TABLE, out, PARQUET, out_schema, rows_out)],
            diagnostics=diagnostics,
            warnings=warnings,
            rows_out=rows_out,
        )


class NodeRegistry:
    def __init__(self) -> None:
        self._defs: dict[tuple[str, int], NodeDefinition] = {}

    def register(self, definition: NodeDefinition) -> None:
        key = (definition.type, definition.version)
        if key in self._defs:
            raise ValueError(f"duplicate node registration {key}")
        self._defs[key] = definition

    def get(self, type_: str, version: int) -> NodeDefinition | None:
        return self._defs.get((type_, version))

    def all(self) -> list[NodeDefinition]:
        return [self._defs[k] for k in sorted(self._defs)]
