"""Statistical method registry and analysis runs (P3).

Methods execute only in the runner (isolated job process) through the shared engine
``run_method``; the API validates the configuration against the snapshot schema first so
mistakes surface as 422 before anything is queued. Nothing is executed implicitly.
"""

from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Depends, Path, Query
from fastapi.responses import Response
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from axiom_api import jobs as jobq
from axiom_api.errors import ApiError, not_found
from axiom_api.persistence.db import new_id
from axiom_api.persistence.models import AnalysisResult, Workflow
from axiom_api.routes.deps import UUID_PATTERN, PageParams
from axiom_api.schemas import (
    AnalysisResultOut,
    AnalysisResultSummaryOut,
    AnalysisRunRequest,
    AnalysisToWorkflow,
    JobOut,
    Page,
    ProjectAnalysisRunRequest,
    WorkflowOut,
)
from axiom_api.services.catalog import (
    artifact_out,
    get_artifact,
    get_project,
    get_version,
    name_key,
    read_json_artifact,
)
from axiom_api.state import AppState, get_session, get_state
from axiom_engine.contracts.schema import DatasetSchema
from axiom_engine.contracts.stats import MethodInfo, StatEnvelope
from axiom_engine.contracts.workflow import (
    EdgeSpec,
    LayoutPosition,
    NodeSpec,
    WorkflowDocument,
    WorkflowGraph,
)
from axiom_engine.errors import EngineError
from axiom_engine.execution.context import ExecutionContext
from axiom_engine.mechanistic.model import SimulateRequest, SimulationResult, simulate
from axiom_engine.mechanistic.templates import TemplateInfo, template_infos
from axiom_engine.stats.advisor import (
    AdvisorGoal,
    AdvisorRequest,
    AdvisorResponse,
    advise,
    advisor_goals,
)
from axiom_engine.stats.power import PowerRequest, PowerResult, power_analysis
from axiom_engine.stats.registry import get_method, list_methods, method_registry
from axiom_engine.stats.report import result_html, summary_csv, table_csv

router = APIRouter(tags=["analysis"])
SessionDep = Annotated[Session, Depends(get_session)]
StateDep = Annotated[AppState, Depends(get_state)]
Id = Annotated[str, Path(pattern=UUID_PATTERN)]


@router.get("/stat-methods", response_model=list[MethodInfo])
def read_methods() -> list[MethodInfo]:
    return list_methods()


@router.get("/stat-methods/{method_id}", response_model=MethodInfo)
def read_method(method_id: Annotated[str, Path(max_length=64)]) -> MethodInfo:
    method = method_registry().get(method_id)
    if method is None:
        raise not_found("statistical method")
    return method.info()


@router.post("/power-analysis", response_model=PowerResult)
def run_power(body: PowerRequest) -> PowerResult:
    """Sample size / power / detectable effect (no data; computed synchronously)."""
    return power_analysis(body)


@router.get("/mechanistic/templates", response_model=list[TemplateInfo])
def read_templates() -> list[TemplateInfo]:
    """Curated mechanistic templates: equations, units, bounds, structural assumptions."""
    return template_infos()


@router.post("/mechanistic/simulate", response_model=SimulationResult)
def run_simulation(body: SimulateRequest) -> SimulationResult:
    """Data-free, bounded simulation (≤ 2,000 points) computed synchronously. Calibration
    to data runs as the registry method ``mech.fit`` in the job runner."""
    return simulate(body)


@router.post("/dataset-versions/{version_id}/analysis-runs", response_model=JobOut, status_code=202)
def run_analysis(version_id: Id, body: AnalysisRunRequest, session: SessionDep) -> JobOut:
    version, dataset = get_version(session, version_id)
    method = get_method(body.method_id)
    config = method.parse(body.config)
    method.validate(DatasetSchema.model_validate(version.schema_json), config)  # 422 early
    resolved = config.model_dump(mode="json")
    job = jobq.enqueue(
        session,
        project_id=dataset.project_id,
        kind="analysis.run",
        payload={
            "dataset_version_id": version.id,
            "method_id": method.id,
            "method_version": method.version,
            "config": resolved,
        },
        parameters={"method_id": method.id, "method_version": method.version, **resolved},
        input_manifest={
            "dataset_version_id": version.id,
            "normalized_artifact_id": version.normalized_artifact_id,
            "digest": version.digest,
        },
    )
    session.commit()
    return JobOut.model_validate(job)


@router.post("/projects/{project_id}/analysis-runs", response_model=JobOut, status_code=202)
def run_project_analysis(
    project_id: Id, body: ProjectAnalysisRunRequest, session: SessionDep
) -> JobOut:
    """Build.md route: same as the version-scoped route; the version must be in the project."""
    _, dataset = get_version(session, body.dataset_version_id)
    if dataset.project_id != project_id:
        raise not_found("dataset version")
    return run_analysis(
        body.dataset_version_id,
        AnalysisRunRequest(method_id=body.method_id, config=body.config),
        session,
    )


@router.get(
    "/projects/{project_id}/analysis-results", response_model=Page[AnalysisResultSummaryOut]
)
def list_results(
    project_id: Id,
    session: SessionDep,
    page: PageParams,
    dataset_version_id: Annotated[str | None, Query(pattern=UUID_PATTERN)] = None,
    method_id: Annotated[str | None, Query(max_length=64)] = None,
) -> Page[AnalysisResultSummaryOut]:
    get_project(session, project_id)
    where = [AnalysisResult.project_id == project_id]
    if dataset_version_id:
        where.append(AnalysisResult.dataset_version_id == dataset_version_id)
    if method_id:
        where.append(AnalysisResult.method_id == method_id)
    total = session.scalar(select(func.count()).select_from(AnalysisResult).where(*where)) or 0
    rows = session.scalars(
        select(AnalysisResult)
        .where(*where)
        .order_by(AnalysisResult.created_at.desc(), AnalysisResult.id.desc())
        .limit(page.limit)
        .offset(page.offset)
    ).all()
    return Page(
        items=[AnalysisResultSummaryOut.model_validate(r) for r in rows],
        total=total,
        limit=page.limit,
        offset=page.offset,
    )


@router.get("/analysis-results/{result_id}", response_model=AnalysisResultOut)
def read_result(result_id: Id, session: SessionDep, state: StateDep) -> AnalysisResultOut:
    record = session.get(AnalysisResult, result_id)
    if record is None:
        raise not_found("analysis result")
    artifact = get_artifact(session, record.artifact_id)
    try:
        envelope = StatEnvelope.model_validate(read_json_artifact(state.store, artifact))
    except ValueError as exc:
        raise EngineError("artifact_corrupt", "The stored result could not be read.") from exc
    summary = AnalysisResultSummaryOut.model_validate(record)
    return AnalysisResultOut(
        **summary.model_dump(),
        config=record.config,
        artifact=artifact_out(artifact),
        envelope=envelope,
    )


@router.get("/stat-advisor/goals", response_model=list[AdvisorGoal])
def read_advisor_goals() -> list[AdvisorGoal]:
    return advisor_goals()


@router.post("/dataset-versions/{version_id}/advisor", response_model=AdvisorResponse)
def run_advisor(
    version_id: Id, body: AdvisorRequest, session: SessionDep, state: StateDep
) -> AdvisorResponse:
    """Deterministic method recommendations. Reads structural facts only; runs nothing."""
    version, _ = get_version(session, version_id)
    schema = DatasetSchema.model_validate(version.schema_json)
    path = state.store.resolve(get_artifact(session, version.normalized_artifact_id).locator)
    staging = state.store.new_staging_dir()
    try:
        return advise(path, schema, body, ExecutionContext(staging, state.limits))
    finally:
        state.store.remove_staging_dir(staging)


def _load(session: Session, state: AppState, result_id: str) -> tuple[AnalysisResult, StatEnvelope]:
    record = session.get(AnalysisResult, result_id)
    if record is None:
        raise not_found("analysis result")
    artifact = get_artifact(session, record.artifact_id)
    return record, StatEnvelope.model_validate(read_json_artifact(state.store, artifact))


@router.get(
    "/analysis-results/{result_id}/export",
    response_class=Response,
    responses={200: {"content": {"text/csv": {}, "text/html": {}, "application/json": {}}}},
)
def export_result(
    result_id: Id,
    session: SessionDep,
    state: StateDep,
    format: Annotated[str, Query(pattern="^(json|summary_csv|table_csv|html)$")] = "html",
    table: Annotated[str | None, Query(max_length=64, pattern=r"^[A-Za-z0-9_]+$")] = None,
) -> Response:
    """Exports derived only from the stored envelope (never recomputed)."""
    record, env = _load(session, state, result_id)
    stem = f"axiom-{record.method_id.replace('.', '-')}-{record.id[:8]}"
    headers = {
        "X-Content-Type-Options": "nosniff",
        "Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'; sandbox",
    }
    if format == "json":
        body, media, name = env.model_dump_json(indent=2), "application/json", f"{stem}.json"
    elif format == "summary_csv":
        body, media, name = summary_csv(env), "text/csv", f"{stem}-summary.csv"
    elif format == "table_csv":
        if not table:
            raise ApiError(422, "table_required", "Choose a table to export.")
        body, media, name = table_csv(env, table), "text/csv", f"{stem}-{table}.csv"
    else:
        body, media, name = result_html(env, title=record.title), "text/html", f"{stem}.html"
    headers["Content-Disposition"] = f'attachment; filename="{name}"'
    return Response(content=body, media_type=media, headers=headers)


@router.post("/analysis-results/{result_id}/workflow", response_model=WorkflowOut, status_code=201)
def result_to_workflow(
    result_id: Id, body: AnalysisToWorkflow, session: SessionDep, state: StateDep
) -> WorkflowOut:
    """Create a workflow (draft) that reproduces this analysis as a node: the source pinned
    to the same dataset version, and an ``analysis.<method>`` node with the same config."""
    from axiom_api.routes.workflows import _workflow_out  # noqa: PLC0415 - shared serializer

    record, env = _load(session, state, result_id)
    method = method_registry().get(record.method_id)
    if method is None or method.version != record.method_version:
        raise ApiError(
            409, "method_version_unavailable", "This method version is no longer installed."
        )
    doc = WorkflowDocument(
        graph=WorkflowGraph(
            nodes=[
                NodeSpec(
                    id="source",
                    type="dataset.source",
                    version=1,
                    config={"dataset_version_id": record.dataset_version_id},
                ),
                NodeSpec(
                    id="analysis",
                    type=method.node_type,
                    version=method.version,
                    config=env.parameters,
                ),
            ],
            edges=[
                EdgeSpec(from_node="source", from_port="table", to_node="analysis", to_port="table")
            ],
        ),
        layout={"source": LayoutPosition(x=80, y=120), "analysis": LayoutPosition(x=380, y=120)},
    )
    name = body.name or record.title
    wf = Workflow(
        id=new_id(),
        project_id=record.project_id,
        name=name,
        name_key=name_key(name),
        description=(
            f"Created from analysis result {record.id} "
            f"({record.method_id} v{record.method_version})."
        ),
        draft_json=doc.model_dump(mode="json"),
    )
    session.add(wf)
    try:
        session.commit()
    except IntegrityError as exc:
        raise ApiError(
            409, "workflow_name_conflict", "A workflow with this name already exists."
        ) from exc
    return _workflow_out(session, wf)
