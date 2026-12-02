"""Statistical method registry and analysis runs (P3).

Methods execute only in the runner (isolated job process) through the shared engine
``run_method``; the API validates the configuration against the snapshot schema first so
mistakes surface as 422 before anything is queued. Nothing is executed implicitly.
"""

from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Depends, Path, Query
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from axiom_api import jobs as jobq
from axiom_api.errors import not_found
from axiom_api.persistence.models import AnalysisResult
from axiom_api.routes.deps import UUID_PATTERN, PageParams
from axiom_api.schemas import (
    AnalysisResultOut,
    AnalysisResultSummaryOut,
    AnalysisRunRequest,
    JobOut,
    Page,
)
from axiom_api.services.catalog import (
    artifact_out,
    get_artifact,
    get_project,
    get_version,
    read_json_artifact,
)
from axiom_api.state import AppState, get_session, get_state
from axiom_engine.contracts.schema import DatasetSchema
from axiom_engine.contracts.stats import MethodInfo, StatEnvelope
from axiom_engine.errors import EngineError
from axiom_engine.stats.power import PowerRequest, PowerResult, power_analysis
from axiom_engine.stats.registry import get_method, list_methods, method_registry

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
