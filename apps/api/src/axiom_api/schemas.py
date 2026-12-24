"""API request/response models (Pydantic is authoritative; TS types are generated)."""

from __future__ import annotations

import datetime as dt
from typing import Any, Generic, Literal, TypeVar

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from axiom_api.jobs import JobState
from axiom_engine.contracts.envelope import Notice
from axiom_engine.contracts.ingestion import (
    CsvDialect,
    ImportOptions,
    SourceFormat,
    SourceInspection,
    XlsxOptions,
)
from axiom_engine.contracts.ml import ModelEnvelope
from axiom_engine.contracts.profile import ProfileEnvelope
from axiom_engine.contracts.quality import QualityEnvelope
from axiom_engine.contracts.schema import DatasetSchema
from axiom_engine.contracts.stats import StatEnvelope
from axiom_engine.contracts.workflow import WorkflowDocument

T = TypeVar("T")


class Page(BaseModel, Generic[T]):
    items: list[T]
    total: int
    limit: int
    offset: int


def _clean_name(value: str) -> str:
    value = " ".join(value.split())
    if not value:
        raise ValueError("name cannot be blank")
    if any(ord(ch) < 32 for ch in value):
        raise ValueError("name cannot contain control characters")
    return value


class HealthOut(BaseModel):
    status: Literal["ok"]
    version: str
    database: Literal["ok"]
    schema_revision: str | None


class ProjectCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str = Field(min_length=1, max_length=120)
    description: str | None = Field(default=None, max_length=2000)

    @field_validator("name")
    @classmethod
    def _name(cls, v: str) -> str:
        return _clean_name(v)


class ProjectOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: str
    name: str
    description: str | None
    created_at: dt.datetime
    updated_at: dt.datetime
    archived_at: dt.datetime | None
    # Server mode: the signed-in user's role (viewer, editor or owner). Local mode: owner.
    role: str = "owner"


class JobOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: str
    run_id: str
    project_id: str
    kind: str
    state: JobState
    attempt: int
    cancel_requested: bool
    retry_of: str | None
    result: dict[str, Any] | None
    error_code: str | None
    error_message: str | None
    error_details: dict[str, Any] | None
    created_at: dt.datetime
    started_at: dt.datetime | None
    finished_at: dt.datetime | None
    heartbeat_at: dt.datetime | None


class RunOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: str
    project_id: str
    kind: str
    status: JobState
    parameters: dict[str, Any]
    input_manifest: dict[str, Any]
    environment: dict[str, Any]
    environment_hash: str | None
    resource_usage: dict[str, Any] | None = None
    seed: int | None
    retry_of: str | None
    error_code: str | None
    error_message: str | None
    created_at: dt.datetime
    started_at: dt.datetime | None
    finished_at: dt.datetime | None


class UploadOut(BaseModel):
    id: str
    project_id: str
    display_name: str
    byte_size: int
    digest: str
    source_format: SourceFormat
    created_at: dt.datetime
    inspection: SourceInspection | None = Field(
        description="Automatic inspection result; null when the file needs explicit options."
    )
    inspection_error: Notice | None = None


class ImportRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    upload_id: str = Field(pattern=r"^[0-9a-f-]{36}$")
    dataset_name: str | None = Field(default=None, min_length=1, max_length=120)
    dataset_id: str | None = Field(default=None, pattern=r"^[0-9a-f-]{36}$")
    options: ImportOptions

    @field_validator("dataset_name")
    @classmethod
    def _name(cls, v: str | None) -> str | None:
        return None if v is None else _clean_name(v)

    @model_validator(mode="after")
    def _one_target(self) -> ImportRequest:
        if (self.dataset_name is None) == (self.dataset_id is None):
            raise ValueError(
                "provide exactly one of dataset_name (new) or dataset_id (new version)"
            )
        return self


class InspectRequest(BaseModel):
    """Re-inspection options: a CSV dialect or an XLSX worksheet selection."""

    model_config = ConfigDict(extra="forbid")

    dialect: CsvDialect | None = None
    xlsx: XlsxOptions | None = None


class ArtifactOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: str
    kind: str
    media_type: str
    digest: str
    byte_size: int
    created_at: dt.datetime


class DatasetVersionOut(BaseModel):
    id: str
    dataset_id: str
    version_number: int
    parent_version_id: str | None
    digest: str
    dataset_schema: DatasetSchema
    row_count: int
    rejected_line_count: int
    source_format: str
    source_display_name: str | None
    import_options: dict[str, Any]
    warnings: list[Notice]
    import_run_id: str
    raw_artifact: ArtifactOut
    normalized_artifact: ArtifactOut
    rejects_artifact: ArtifactOut | None
    created_at: dt.datetime


class DatasetOut(BaseModel):
    id: str
    project_id: str
    name: str
    created_at: dt.datetime
    latest_version: DatasetVersionOut | None
    version_count: int


class PreviewOut(BaseModel):
    dataset_version_id: str
    columns: list[str]
    logical_types: list[str]
    rows: list[list[Any]]
    offset: int
    limit: int
    total_rows: int
    ordering: Literal["source_row_order"] = "source_row_order"
    value_encoding: str = Field(
        default="decimals, dates, timestamps and integers beyond 2^53-1 are strings; "
        "non-finite floats are 'NaN'/'Infinity'/'-Infinity'; null is missing"
    )


class ProfileReportOut(BaseModel):
    id: str
    dataset_version_id: str
    run_id: str
    created_at: dt.datetime
    artifact: ArtifactOut
    csv_artifact: ArtifactOut | None
    html_artifact: ArtifactOut | None
    envelope: ProfileEnvelope


class QualityReportOut(BaseModel):
    id: str
    dataset_version_id: str
    run_id: str
    created_at: dt.datetime
    artifact: ArtifactOut
    csv_artifact: ArtifactOut
    envelope: QualityEnvelope


class RejectsOut(BaseModel):
    dataset_version_id: str
    rejected_line_count: int
    evidence_truncated: bool
    line_numbering: str
    rows: list[dict[str, Any]]


# --- workflows (P2) --------------------------------------------------------------------
class WorkflowCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str = Field(min_length=1, max_length=120)
    description: str | None = Field(default=None, max_length=2000)
    document: WorkflowDocument | None = None

    @field_validator("name")
    @classmethod
    def _name(cls, v: str) -> str:
        return _clean_name(v)


class DocumentBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    document: WorkflowDocument


class RevisionOut(BaseModel):
    id: str
    workflow_id: str
    version_number: int
    graph_digest: str
    document: WorkflowDocument
    created_at: dt.datetime
    created: bool = True


class WorkflowOut(BaseModel):
    id: str
    project_id: str
    name: str
    description: str | None
    draft: WorkflowDocument
    latest_revision: RevisionOut | None
    revision_count: int
    created_at: dt.datetime
    updated_at: dt.datetime


class RunRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    use_cache: bool = True


class NodeOutputOut(BaseModel):
    port: str
    port_type: str
    artifact_id: str
    digest: str
    media_type: str
    byte_size: int
    row_count: int | None = None
    dataset_schema: DatasetSchema | None = None


class NodeRunOut(BaseModel):
    id: str
    run_id: str
    node_id: str
    node_type: str
    node_version: int
    status: str
    position: int
    resolved_config: dict[str, Any]
    cache_key: str | None
    cache_hit: bool
    inputs: dict[str, Any]
    outputs: list[NodeOutputOut]
    rows_in: dict[str, Any]
    rows_out: int | None
    diagnostics: dict[str, Any]
    warnings: list[Notice]
    duration_ms: int | None
    error_code: str | None
    error_message: str | None
    error_details: dict[str, Any]


class LineageNode(BaseModel):
    artifact_id: str
    kind: str
    digest: str
    label: str


class LineageLink(BaseModel):
    input_artifact_id: str
    output_artifact_id: str
    node_run_id: str
    run_id: str
    node_id: str
    node_type: str
    relation: str


class LineageOut(BaseModel):
    root_artifact_id: str
    nodes: list[LineageNode]
    links: list[LineageLink]
    truncated: bool


class SqlExportOut(BaseModel):
    target: str
    supported: bool
    sql: str | None
    blockers: list[str]
    limitations: list[str]
    inputs: list[str] = Field(description="Dataset version ids used as {{input:<id>}} placeholders")


# --- SQL workspace (P2.4) ---------------------------------------------------------------
class QueryTable(BaseModel):
    model_config = ConfigDict(extra="forbid")

    alias: str = Field(pattern=r"^[a-z][a-z0-9_]{0,62}$")
    dataset_version_id: str = Field(pattern=r"^[0-9a-f-]{36}$")


class QueryRunRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    sql: str = Field(min_length=1, max_length=20_000)
    tables: list[QueryTable] = Field(min_length=1, max_length=10)
    max_rows: int = Field(default=1000, ge=1, le=5000)
    timeout_s: float = Field(default=30.0, gt=0, le=120)


class QueryRunOut(BaseModel):
    run_id: str
    sql: str = Field(description="Normalized SQL that was executed")
    columns: list[str]
    physical_types: list[str]
    rows: list[list[Any]]
    row_count: int
    truncated: bool
    elapsed_ms: int
    tables: dict[str, str] = Field(description="alias -> dataset version id")


# --- statistical analysis (P3) ----------------------------------------------------------
class AnalysisRunRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    method_id: str = Field(min_length=1, max_length=64)
    config: dict[str, Any] = Field(default_factory=dict)


class ProjectAnalysisRunRequest(AnalysisRunRequest):
    dataset_version_id: str = Field(pattern=r"^[0-9a-f-]{36}$")


class AnalysisResultSummaryOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: str
    project_id: str
    dataset_version_id: str
    run_id: str
    method_id: str
    method_version: int
    status: str
    title: str
    n_rows: int
    n_used: int
    created_at: dt.datetime


class AnalysisResultOut(AnalysisResultSummaryOut):
    config: dict[str, Any]
    artifact: ArtifactOut
    envelope: StatEnvelope


class AnalysisToWorkflow(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str | None = Field(None, min_length=1, max_length=120)


# --- P4: predictive models ------------------------------------------------------------
class ModelTrainRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    config: dict[str, Any] = Field(description="A TrainingConfig (task-discriminated)")


class ModelVersionSummaryOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: str
    project_id: str
    dataset_version_id: str
    run_id: str
    name: str
    task: str
    algorithm: str
    status: str
    target: str | None
    primary_metric: str | None
    metrics: dict[str, Any]
    created_at: dt.datetime


class ModelVersionOut(ModelVersionSummaryOut):
    feature_schema: list[dict[str, Any]]
    config: dict[str, Any]
    engine_version: int
    environment_hash: str
    envelope: ModelEnvelope
    predictions_artifact: ArtifactOut
    can_score: bool = Field(description="Supervised/clustering models can score new data")


class ModelPredictRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    dataset_version_id: str = Field(pattern=r"^[0-9a-f-]{36}$")
    keep_columns: list[str] = Field(default_factory=list, max_length=20)


class ModelPredictionOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: str
    model_version_id: str
    input_dataset_version_id: str
    output_dataset_version_id: str
    run_id: str
    report: dict[str, Any]
    n_rows: int
    created_at: dt.datetime
