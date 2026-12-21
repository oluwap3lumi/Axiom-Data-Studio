"""The copilot's complete tool set.

Every tool has a Pydantic argument model, runs inside one project and falls in one of two
groups. Read tools return metadata at once. Everything else (creating a workflow, queueing a
run, or sending result values or rows to the provider) only records a *pending action*: the
user sees the exact arguments or payload and decides. There is no tool for SQL, code, files,
settings, exports or the network.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, Literal

from fastapi import Response
from pydantic import BaseModel, ConfigDict, Field, JsonValue, ValidationError
from sqlalchemy import select
from sqlalchemy.orm import Session

from axiom_api.errors import ApiError, not_found
from axiom_api.persistence.models import (
    AnalysisResult,
    CopilotAction,
    CopilotConversation,
    Dataset,
    DatasetVersion,
    DecisionRun,
    Job,
    ModelVersion,
    Workflow,
    WorkflowRevision,
)
from axiom_api.routes.analysis import run_project_analysis
from axiom_api.routes.datasets import preview
from axiom_api.routes.workflows import create_revision, create_workflow, enqueue_revision_run
from axiom_api.schemas import DocumentBody, ProjectAnalysisRunRequest, WorkflowCreate
from axiom_api.services.catalog import get_artifact, get_version, read_json_artifact
from axiom_api.services.reports import ReportDefinition, render
from axiom_api.services.workflows import validate_for_project
from axiom_api.state import AppState
from axiom_engine.contracts.schema import DatasetSchema
from axiom_engine.contracts.workflow import WorkflowDocument
from axiom_engine.errors import EngineError
from axiom_engine.nodes import builtin_registry
from axiom_engine.stats.registry import get_method, list_methods

UUID = r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$"
MAX_ITEMS = 50
MAX_CLAIMS = 300
MAX_ROWS = 20


class _Args(BaseModel):
    model_config = ConfigDict(extra="forbid")


class NoArgs(_Args):
    pass


class SchemaArgs(_Args):
    dataset_version_id: str = Field(pattern=UUID)


class MethodArgs(_Args):
    method_id: str = Field(min_length=1, max_length=64)


class NodeTypeArgs(_Args):
    node_type: str = Field(min_length=1, max_length=64)


class ValidateArgs(_Args):
    document: WorkflowDocument


class ProposeWorkflowArgs(_Args):
    name: str = Field(min_length=1, max_length=120)
    document: WorkflowDocument


class AnalysisArgs(_Args):
    dataset_version_id: str = Field(pattern=UUID)
    method_id: str = Field(min_length=1, max_length=64)
    config: dict[str, JsonValue]


class WorkflowRunArgs(_Args):
    revision_id: str = Field(pattern=UUID)


class ResultArgs(_Args):
    kind: Literal["analysis_result", "model_version", "decision_run"]
    result_id: str = Field(pattern=UUID)


class RowsArgs(_Args):
    dataset_version_id: str = Field(pattern=UUID)
    columns: list[str] = Field(min_length=1, max_length=20)
    limit: int = Field(5, ge=1, le=MAX_ROWS)


@dataclass
class Ctx:
    session: Session
    state: AppState
    conv: CopilotConversation


@dataclass
class Pending:
    """What the user is asked to approve."""

    kind: Literal["change", "share"]
    summary: str
    args: dict[str, Any]
    payload: dict[str, Any] | None = None  # for shares: exactly what would be sent


# --- read tools (metadata only) -------------------------------------------------------------
def _list_datasets(c: Ctx, _: NoArgs) -> dict[str, Any]:
    rows = c.session.execute(
        select(Dataset, DatasetVersion)
        .join(DatasetVersion, DatasetVersion.id == Dataset.latest_version_id)
        .where(Dataset.project_id == c.conv.project_id, Dataset.archived_at.is_(None))
        .order_by(Dataset.created_at.desc())
        .limit(MAX_ITEMS)
    ).all()
    return {
        "datasets": [
            {
                "name": d.name,
                "dataset_version_id": v.id,
                "version": v.version_number,
                "rows": v.row_count,
            }
            for d, v in rows
        ]
    }


def _version(c: Ctx, version_id: str) -> tuple[DatasetVersion, Dataset]:
    version, dataset = get_version(c.session, version_id)
    if dataset.project_id != c.conv.project_id:
        raise not_found("dataset version")
    return version, dataset


def _inspect_schema(c: Ctx, a: SchemaArgs) -> dict[str, Any]:
    version, dataset = _version(c, a.dataset_version_id)
    schema = DatasetSchema.model_validate(version.schema_json)
    return {
        "dataset": dataset.name,
        "dataset_version_id": version.id,
        "rows": version.row_count,
        "columns": [
            {"name": col.name, "type": col.logical_type.value, "unit": col.unit}
            for col in schema.columns
        ],
        "note": "Names and types only. No cell values are included.",
    }


def _list_methods(_: Ctx, __: NoArgs) -> dict[str, Any]:
    return {
        "methods": [
            {"method_id": m.id, "title": m.title, "purpose": m.purpose} for m in list_methods()
        ]
    }


def _describe_method(_: Ctx, a: MethodArgs) -> dict[str, Any]:
    info = get_method(a.method_id).info().model_dump(mode="json")
    keys = ("id", "title", "purpose", "roles", "parameters_schema", "assumptions", "limitations")
    return {k: info[k] for k in keys}


def _list_node_types(_: Ctx, __: NoArgs) -> dict[str, Any]:
    return {
        "node_types": [
            {"type": n.type, "version": n.version, "title": n.title}
            for n in (d.describe() for d in builtin_registry().all())
        ]
    }


def _describe_node_type(_: Ctx, a: NodeTypeArgs) -> dict[str, Any]:
    for d in builtin_registry().all():
        info = d.describe()
        if info.type == a.node_type:
            return info.model_dump(
                mode="json",
                include={"type", "version", "description", "inputs", "outputs", "config_schema"},
            )
    raise not_found("node type")


def _validate(c: Ctx, doc: WorkflowDocument) -> dict[str, Any]:
    report, _, _ = validate_for_project(c.session, c.conv.project_id, doc.graph)
    return {
        "valid": report.valid,
        "errors": [
            e.model_dump(mode="json", include={"code", "message", "node_id"}) for e in report.errors
        ],
    }


def _validate_workflow(c: Ctx, a: ValidateArgs) -> dict[str, Any]:
    return _validate(c, a.document)


def _list_workflows(c: Ctx, _: NoArgs) -> dict[str, Any]:
    rows = c.session.execute(
        select(Workflow, WorkflowRevision)
        .join(WorkflowRevision, WorkflowRevision.id == Workflow.latest_revision_id)
        .where(Workflow.project_id == c.conv.project_id, Workflow.archived_at.is_(None))
        .order_by(Workflow.updated_at.desc())
        .limit(MAX_ITEMS)
    ).all()
    return {
        "workflows": [
            {"name": w.name, "revision_id": r.id, "revision": r.version_number} for w, r in rows
        ]
    }


def _item(kind: str, rid: str, title: str, method: str) -> dict[str, Any]:
    return {"kind": kind, "result_id": rid, "title": title, "method": method}


def _list_results(c: Ctx, _: NoArgs) -> dict[str, Any]:
    pid = c.conv.project_id
    items: list[tuple[Any, dict[str, Any]]] = []
    for a in c.session.scalars(
        select(AnalysisResult)
        .where(AnalysisResult.project_id == pid)
        .order_by(AnalysisResult.created_at.desc())
        .limit(MAX_ITEMS)
    ):
        items.append((a.created_at, _item("analysis_result", a.id, a.title, a.method_id)))
    for m in c.session.scalars(
        select(ModelVersion)
        .where(ModelVersion.project_id == pid)
        .order_by(ModelVersion.created_at.desc())
        .limit(MAX_ITEMS)
    ):
        items.append((m.created_at, _item("model_version", m.id, m.name, m.algorithm)))
    for d in c.session.scalars(
        select(DecisionRun)
        .where(DecisionRun.project_id == pid)
        .order_by(DecisionRun.created_at.desc())
        .limit(MAX_ITEMS)
    ):
        items.append((d.created_at, _item("decision_run", d.id, d.label, d.kind)))
    items.sort(key=lambda t: t[0], reverse=True)
    return {
        "results": [i for _, i in items[:MAX_ITEMS]],
        "note": "Titles and methods only. Use get_result for values.",
    }


# --- values: shared only with approval --------------------------------------------------------
def _claims_payload(c: Ctx, a: ResultArgs) -> dict[str, Any]:
    """Stored values as numbered claims, read by the report renderer (nothing recomputed)."""
    section: dict[str, Any] = {"kind": a.kind, "ref_id": a.result_id}
    if a.kind == "analysis_result":
        rec = c.session.get(AnalysisResult, a.result_id)
        if rec is None or rec.project_id != c.conv.project_id:
            raise not_found("analysis result")
        env = read_json_artifact(c.state.store, get_artifact(c.session, rec.artifact_id))
        section["tables"] = [t["name"] for t in env["result"].get("tables", [])][:10]
    definition = ReportDefinition.model_validate({"title": "copilot", "sections": [section]})
    doc = render(
        c.session, c.state.store, c.conv.project_id, definition, render_id="", report_id=""
    )
    sec, evidence = doc["sections"][0], {e["id"]: e for e in doc["evidence"]}

    def claim(label: str, cell: dict[str, Any]) -> dict[str, Any]:
        c.conv.claim_seq += 1
        ev = evidence[cell["evidence"]]
        return {
            "ref": f"C{c.conv.claim_seq}",
            "label": label,
            "value": cell["value"],
            "unit": cell.get("unit"),
            "evidence": {
                "artifact_id": ev["artifact_id"],
                "sha256": ev["sha256"],
                "method": ev["method"],
                "pointer": cell["pointer"],
            },
        }

    claims = [claim(x["label"], x) for x in sec["claims"][:MAX_CLAIMS]]
    omitted = len(sec["claims"]) > MAX_CLAIMS
    for table in sec["tables"]:
        for i, row in enumerate(table["rows"]):
            if len(claims) + len(row) > MAX_CLAIMS:
                omitted = True
                break
            # Text cells label the row; the other cells become claims.
            texts = [x["value"] for x in row if isinstance(x["value"], str)]
            where = " / ".join(texts) or f"row {i + 1}"
            claims += [
                claim(f"{table['name']}: {where}: {col}", x)
                for col, x in zip(table["columns"], row, strict=True)
                if not isinstance(x["value"], str)
            ]
    return {
        "title": sec["heading"],
        "status": sec["status"],
        "claims": claims,
        "claims_omitted": omitted,
        "assumptions": sec["assumptions"],
        "limitations": sec["limitations"],
    }


def _get_result(c: Ctx, a: ResultArgs) -> dict[str, Any] | Pending:
    payload = _claims_payload(c, a)
    if c.conv.share_results:  # the user agreed to this when starting the conversation
        return payload
    return Pending(
        "share",
        f"Send {len(payload['claims'])} result values from “{payload['title']}” to the AI provider",
        a.model_dump(mode="json"),
        payload,
    )


def _request_rows(c: Ctx, a: RowsArgs) -> Pending:
    version, dataset = _version(c, a.dataset_version_id)
    page = preview(version.id, c.session, c.state, 0, a.limit)
    missing = [x for x in a.columns if x not in page.columns]
    if missing:
        raise EngineError("unknown_column", f"The dataset has no column {missing[0]!r}.")
    idx = [page.columns.index(x) for x in a.columns]
    rows = [[r[i] for i in idx] for r in page.rows]
    return Pending(
        "share",
        f"Send {len(rows)} raw rows ({len(a.columns)} columns) of “{dataset.name}” to the AI "
        "provider",
        a.model_dump(mode="json"),
        {"dataset": dataset.name, "columns": a.columns, "rows": rows, "note": "First rows only."},
    )


# --- changes: executed only after approval ----------------------------------------------------
def _propose_workflow(c: Ctx, a: ProposeWorkflowArgs) -> dict[str, Any] | Pending:
    check = _validate(c, a.document)
    if not check["valid"]:
        return {"status": "invalid", **check}
    return Pending(
        "change",
        f"Create workflow “{a.name}” with {len(a.document.graph.nodes)} nodes",
        a.model_dump(mode="json"),
    )


def _request_analysis(c: Ctx, a: AnalysisArgs) -> Pending:
    version, dataset = _version(c, a.dataset_version_id)
    method = get_method(a.method_id)
    config = method.parse(a.config)
    method.validate(DatasetSchema.model_validate(version.schema_json), config)
    return Pending(
        "change",
        f"Run “{method.info().title}” on “{dataset.name}” (version {version.version_number})",
        {**a.model_dump(mode="json"), "config": config.model_dump(mode="json")},
    )


def _revision(c: Ctx, revision_id: str) -> tuple[WorkflowRevision, Workflow]:
    rev = c.session.get(WorkflowRevision, revision_id)
    wf = c.session.get(Workflow, rev.workflow_id) if rev else None
    if rev is None or wf is None or wf.project_id != c.conv.project_id:
        raise not_found("workflow revision")
    return rev, wf


def _request_workflow_run(c: Ctx, a: WorkflowRunArgs) -> Pending:
    rev, wf = _revision(c, a.revision_id)
    return Pending(
        "change",
        f"Run workflow “{wf.name}” (revision {rev.version_number})",
        a.model_dump(mode="json"),
    )


def execute(c: Ctx, action: CopilotAction) -> dict[str, Any]:
    """Run an approved action from its stored arguments, through the normal services (which
    validate again). The model is not involved."""
    if action.kind == "share":
        return dict(action.payload or {})
    pid = c.conv.project_id
    if action.tool == "propose_workflow":
        w = ProposeWorkflowArgs.model_validate(action.args)
        wf = create_workflow(pid, WorkflowCreate(name=w.name, document=w.document), c.session)
        rev = create_revision(wf.id, DocumentBody(document=w.document), c.session, Response())
        return {"workflow_id": wf.id, "revision_id": rev.id}
    if action.tool == "request_analysis_run":
        a = AnalysisArgs.model_validate(action.args)
        body = ProjectAnalysisRunRequest.model_validate(a.model_dump())
        return {"job_id": run_project_analysis(pid, body, c.session).id}
    if action.tool == "request_workflow_run":
        rev_row, wf_row = _revision(c, action.args["revision_id"])
        return {"job_id": enqueue_revision_run(c.session, rev_row, wf_row).id}
    raise ApiError(409, "unknown_action", "This action cannot be executed.")


def event_for(session: Session, action: CopilotAction) -> dict[str, Any]:
    """What the model is told about a decision, with the job's current state."""
    out: dict[str, Any] = {"action_id": action.id, "tool": action.tool, "decision": action.status}
    if action.result is not None:
        out["result"] = dict(action.result)
        job = session.get(Job, str(action.result.get("job_id", "")))
        if job is not None:
            out["job_state"] = job.state
    return out


@dataclass
class Tool:
    description: str
    args: type[_Args]
    fn: Callable[[Ctx, Any], dict[str, Any] | Pending]


TOOLS: dict[str, Tool] = {
    "list_datasets": Tool(
        "List the project's datasets with their latest version id and row count.",
        NoArgs,
        _list_datasets,
    ),
    "inspect_schema": Tool(
        "Column names, types and units of a dataset version. No cell values.",
        SchemaArgs,
        _inspect_schema,
    ),
    "list_methods": Tool("List the available statistical methods.", NoArgs, _list_methods),
    "describe_method": Tool(
        "A method's variable roles, parameter schema, assumptions and limitations.",
        MethodArgs,
        _describe_method,
    ),
    "list_node_types": Tool("List workflow node types.", NoArgs, _list_node_types),
    "describe_node_type": Tool(
        "Ports and config schema of a workflow node type.", NodeTypeArgs, _describe_node_type
    ),
    "list_workflows": Tool(
        "List saved workflows and their latest revision id.", NoArgs, _list_workflows
    ),
    "validate_workflow": Tool(
        "Check a workflow document against the project's data. Saves nothing.",
        ValidateArgs,
        _validate_workflow,
    ),
    "propose_workflow": Tool(
        "Propose a new workflow. It is created only if the user approves.",
        ProposeWorkflowArgs,
        _propose_workflow,
    ),
    "request_analysis_run": Tool(
        "Propose running a statistical method. It runs only if the user approves.",
        AnalysisArgs,
        _request_analysis,
    ),
    "request_workflow_run": Tool(
        "Propose running a saved workflow revision. It runs only if the user approves.",
        WorkflowRunArgs,
        _request_workflow_run,
    ),
    "list_results": Tool("List stored results: titles and methods only.", NoArgs, _list_results),
    "get_result": Tool(
        "Stored values of a result as numbered claims to cite. The user may have to approve.",
        ResultArgs,
        _get_result,
    ),
    "request_sample_rows": Tool(
        "Ask to see a few raw rows. The user must approve every request.",
        RowsArgs,
        _request_rows,
    ),
}


def tool_definitions() -> list[dict[str, Any]]:
    return [
        {"name": n, "description": t.description, "input_schema": t.args.model_json_schema()}
        for n, t in TOOLS.items()
    ]


def call(c: Ctx, name: str, raw: Any) -> tuple[dict[str, Any] | Pending, bool]:
    """Validate and run one tool call. Returns (result, is_error)."""
    tool = TOOLS.get(name)
    if tool is None:
        return {"error": "unknown_tool", "message": "This tool does not exist."}, True
    try:
        args = tool.args.model_validate(raw)
    except ValidationError as exc:
        issues = [
            {"loc": ".".join(str(p) for p in e["loc"]), "msg": e["msg"]} for e in exc.errors()[:10]
        ]
        return {"error": "invalid_arguments", "issues": issues}, True
    try:
        return tool.fn(c, args), False
    except (ApiError, EngineError) as exc:
        return {"error": exc.code, "message": exc.message}, True
