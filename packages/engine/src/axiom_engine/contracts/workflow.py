"""Workflow intermediate representation (IR) and execution records (Build.md §4.1).

The executable graph (nodes + edges) is hashed canonically; UI layout and the display name
are stored separately and never affect the digest. Nodes reference stable type/version
pairs and typed, named ports. No free-form code is ever evaluated.
"""

from __future__ import annotations

import hashlib
import json
from enum import StrEnum
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, JsonValue, model_validator

from axiom_engine.contracts.envelope import Notice
from axiom_engine.contracts.schema import DatasetSchema

IR_SCHEMA_VERSION = 1
MAX_NODES = 200
NODE_ID_PATTERN = r"^[A-Za-z][A-Za-z0-9_-]{0,63}$"
PORT_PATTERN = r"^[a-z][a-z0-9_]{0,31}$"


class PortType(StrEnum):
    TABLE = "table"
    PROFILE = "profile"
    QUALITY_REPORT = "quality_report"
    FILE = "file"  # exported file artifact (see ADR-005)
    STATISTICAL_RESULT = "statistical_result"  # StatEnvelope JSON (ADR-007)


class NodeSpec(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: str = Field(pattern=NODE_ID_PATTERN)
    type: str = Field(min_length=1, max_length=64)
    version: int = Field(ge=1)
    config: dict[str, JsonValue] = Field(default_factory=dict)


class EdgeSpec(BaseModel):
    model_config = ConfigDict(extra="forbid")

    from_node: str = Field(pattern=NODE_ID_PATTERN)
    from_port: str = Field(pattern=PORT_PATTERN)
    to_node: str = Field(pattern=NODE_ID_PATTERN)
    to_port: str = Field(pattern=PORT_PATTERN)


class LayoutPosition(BaseModel):
    model_config = ConfigDict(extra="forbid")

    x: float
    y: float


class WorkflowGraph(BaseModel):
    """Executable graph. Structural checks here; semantic checks in the planner."""

    model_config = ConfigDict(extra="forbid")

    schema_version: int = IR_SCHEMA_VERSION
    nodes: list[NodeSpec] = Field(default_factory=list, max_length=MAX_NODES)
    edges: list[EdgeSpec] = Field(default_factory=list, max_length=MAX_NODES * 4)

    @model_validator(mode="after")
    def _version(self) -> WorkflowGraph:
        if self.schema_version != IR_SCHEMA_VERSION:
            raise ValueError(f"unsupported workflow schema_version {self.schema_version}")
        return self

    def canonical(self) -> dict[str, Any]:
        """Order-independent canonical form used for hashing."""
        return {
            "schema_version": self.schema_version,
            "nodes": sorted(
                (n.model_dump(mode="json") for n in self.nodes), key=lambda n: str(n["id"])
            ),
            "edges": sorted(
                (e.model_dump(mode="json") for e in self.edges),
                key=lambda e: (e["to_node"], e["to_port"], e["from_node"], e["from_port"]),
            ),
        }

    def digest(self) -> str:
        return "sha256:" + canonical_hash(self.canonical())


class WorkflowDocument(BaseModel):
    """What the editor saves: the graph plus non-executable presentation data."""

    model_config = ConfigDict(extra="forbid")

    graph: WorkflowGraph
    layout: dict[str, LayoutPosition] = Field(default_factory=dict)


def canonical_hash(value: Any) -> str:
    data = json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(data.encode("utf-8")).hexdigest()


# --- validation -----------------------------------------------------------------------
class ValidationIssue(BaseModel):
    model_config = ConfigDict(extra="forbid")

    code: str
    message: str
    node_id: str | None = None
    field: str | None = None


class ValidationReport(BaseModel):
    model_config = ConfigDict(extra="forbid")

    valid: bool
    graph_digest: str
    errors: list[ValidationIssue]
    warnings: list[ValidationIssue]
    order: list[str] = Field(description="Deterministic topological order (if acyclic)")
    schemas: dict[str, dict[str, DatasetSchema]] = Field(
        default_factory=dict, description="Inferred table schema per node output port"
    )


# --- execution records ------------------------------------------------------------------
class NodeRunStatus(StrEnum):
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    SKIPPED = "skipped"
    CANCELLED = "cancelled"


class OutputRef(BaseModel):
    """A committed node output. ``locator`` is opaque to the engine's callers."""

    model_config = ConfigDict(extra="forbid")

    port: str
    port_type: PortType
    digest: str
    locator: str
    media_type: str
    byte_size: int
    row_count: int | None = None
    dataset_schema: DatasetSchema | None = None


class NodeRunRecord(BaseModel):
    model_config = ConfigDict(extra="forbid")

    node_id: str
    node_type: str
    node_version: int
    status: NodeRunStatus
    resolved_config: dict[str, JsonValue]
    cache_key: str | None = None
    cache_hit: bool = False
    inputs: dict[str, str] = Field(default_factory=dict, description="port -> input digest")
    outputs: list[OutputRef] = Field(default_factory=list)
    rows_in: dict[str, int] = Field(default_factory=dict)
    rows_out: int | None = None
    diagnostics: dict[str, JsonValue] = Field(default_factory=dict)
    warnings: list[Notice] = Field(default_factory=list)
    duration_ms: int | None = None
    error_code: str | None = None
    error_message: str | None = None
    error_details: dict[str, JsonValue] = Field(default_factory=dict)


class RunSummary(BaseModel):
    model_config = ConfigDict(extra="forbid")

    status: NodeRunStatus
    graph_digest: str
    nodes: list[NodeRunRecord]
    environment_hash: str


# --- registry description ------------------------------------------------------------------
class PortInfo(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str
    port_type: PortType
    required: bool = True
    description: str = ""


class NodeTypeInfo(BaseModel):
    model_config = ConfigDict(extra="forbid")

    type: str
    version: int
    title: str
    category: str
    description: str
    inputs: list[PortInfo]
    outputs: list[PortInfo]
    config_schema: dict[str, JsonValue]
    cacheable: bool
    side_effect: bool
    sql_exportable: bool
