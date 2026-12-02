"""Predictive models (P4): training, model registry, exports and scoring.

Training and scoring run only in the runner (isolated job process) through the shared engine.
The API validates configurations against the snapshot schema first (422 before queueing).
There is deliberately **no** model upload/import endpoint: only bundles generated and signed
by this workspace are ever loaded.
"""

from __future__ import annotations

from typing import Annotated, Any

from fastapi import APIRouter, Depends, Path, Query
from fastapi.responses import Response
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from axiom_api import jobs as jobq
from axiom_api.errors import ApiError, not_found
from axiom_api.persistence.models import ModelPrediction, ModelVersion
from axiom_api.routes.deps import UUID_PATTERN, PageParams
from axiom_api.schemas import (
    JobOut,
    ModelPredictionOut,
    ModelPredictRequest,
    ModelTrainRequest,
    ModelVersionOut,
    ModelVersionSummaryOut,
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
from axiom_engine.contracts.ml import ModelEnvelope
from axiom_engine.contracts.schema import NUMERIC_TYPES, DatasetSchema
from axiom_engine.errors import EngineError

router = APIRouter(tags=["models"])
SessionDep = Annotated[Session, Depends(get_session)]
StateDep = Annotated[AppState, Depends(get_state)]
Id = Annotated[str, Path(pattern=UUID_PATTERN)]
SCORABLE = {"regression", "classification", "clustering"}


@router.get("/ml/model-types")
def read_model_types() -> list[dict[str, Any]]:
    from axiom_engine.ml.models import model_types  # noqa: PLC0415 - scikit-learn, lazy

    return [m.model_dump() for m in model_types()]


@router.get("/ml/training-schema")
def read_training_schema() -> dict[str, Any]:
    """JSON Schema of the task-discriminated training configuration."""
    from pydantic import TypeAdapter  # noqa: PLC0415

    from axiom_engine.contracts.ml import TrainingConfig  # noqa: PLC0415

    return TypeAdapter(TrainingConfig).json_schema()


@router.post(
    "/dataset-versions/{version_id}/model-trainings", response_model=JobOut, status_code=202
)
def train_model(version_id: Id, body: ModelTrainRequest, session: SessionDep) -> JobOut:
    from axiom_engine.ml.core import parse_training_config, validate_training  # noqa: PLC0415

    version, dataset = get_version(session, version_id)
    cfg = parse_training_config(body.config)
    validate_training(DatasetSchema.model_validate(version.schema_json), cfg)  # 422 early
    resolved = cfg.model_dump(mode="json")
    job = jobq.enqueue(
        session,
        project_id=dataset.project_id,
        kind="model.train",
        payload={"dataset_version_id": version.id, "config": resolved},
        parameters=resolved,
        input_manifest={
            "dataset_version_id": version.id,
            "normalized_artifact_id": version.normalized_artifact_id,
            "digest": version.digest,
        },
    )
    session.commit()
    return JobOut.model_validate(job)


@router.get("/projects/{project_id}/models", response_model=Page[ModelVersionSummaryOut])
def list_models(
    project_id: Id,
    session: SessionDep,
    page: PageParams,
    task: Annotated[
        str | None, Query(pattern="^(regression|classification|clustering|forecast)$")
    ] = None,
) -> Page[ModelVersionSummaryOut]:
    get_project(session, project_id)
    where = [ModelVersion.project_id == project_id]
    if task:
        where.append(ModelVersion.task == task)
    total = session.scalar(select(func.count()).select_from(ModelVersion).where(*where)) or 0
    rows = session.scalars(
        select(ModelVersion)
        .where(*where)
        .order_by(ModelVersion.created_at.desc(), ModelVersion.id.desc())
        .limit(page.limit)
        .offset(page.offset)
    ).all()
    return Page(
        items=[ModelVersionSummaryOut.model_validate(r) for r in rows],
        total=total,
        limit=page.limit,
        offset=page.offset,
    )


def _load(session: Session, state: AppState, model_id: str) -> tuple[ModelVersion, ModelEnvelope]:
    mv = session.get(ModelVersion, model_id)
    if mv is None:
        raise not_found("model")
    try:
        env = ModelEnvelope.model_validate(
            read_json_artifact(state.store, get_artifact(session, mv.envelope_artifact_id))
        )
    except ValueError as exc:
        raise EngineError("artifact_corrupt", "The stored model result could not be read.") from exc
    return mv, env


@router.get("/models/{model_id}", response_model=ModelVersionOut)
def read_model(model_id: Id, session: SessionDep, state: StateDep) -> ModelVersionOut:
    mv, env = _load(session, state, model_id)
    summary = ModelVersionSummaryOut.model_validate(mv)
    return ModelVersionOut(
        **summary.model_dump(),
        feature_schema=mv.feature_schema,
        config=mv.config,
        engine_version=mv.engine_version,
        environment_hash=mv.environment_hash,
        envelope=env,
        predictions_artifact=artifact_out(get_artifact(session, mv.predictions_artifact_id)),
        can_score=mv.task in SCORABLE,
    )


@router.get(
    "/models/{model_id}/export",
    response_class=Response,
    responses={200: {"content": {"text/markdown": {}, "text/html": {}, "application/json": {}}}},
)
def export_model(
    model_id: Id,
    session: SessionDep,
    state: StateDep,
    format: Annotated[str, Query(pattern="^(json|model_card|html)$")] = "html",
) -> Response:
    """Exports of the stored result only. The model bundle itself is not exportable."""
    from axiom_engine.ml.report import model_card_markdown, model_html  # noqa: PLC0415

    mv, env = _load(session, state, model_id)
    stem = f"axiom-model-{mv.task}-{mv.id[:8]}"
    if format == "json":
        body, media, name = env.model_dump_json(indent=2), "application/json", f"{stem}.json"
    elif format == "model_card":
        body, media, name = model_card_markdown(env), "text/markdown", f"{stem}-card.md"
    else:
        body, media, name = model_html(env, title=mv.name), "text/html", f"{stem}.html"
    return Response(
        content=body,
        media_type=media,
        headers={
            "Content-Disposition": f'attachment; filename="{name}"',
            "X-Content-Type-Options": "nosniff",
            "Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'; sandbox",
        },
    )


@router.post("/models/{model_id}/predictions", response_model=JobOut, status_code=202)
def predict(model_id: Id, body: ModelPredictRequest, session: SessionDep) -> JobOut:
    mv = session.get(ModelVersion, model_id)
    if mv is None:
        raise not_found("model")
    if mv.task not in SCORABLE:
        raise ApiError(
            409, "unsupported_task", "Forecast models produce forecasts, not row scores."
        )
    version, dataset = get_version(session, body.dataset_version_id)
    if dataset.project_id != mv.project_id:
        raise not_found("dataset version")
    # Schema pre-check from recorded metadata (no model loading in the API process).
    schema = {c.name: c for c in DatasetSchema.model_validate(version.schema_json).columns}
    missing = [f["column"] for f in mv.feature_schema if f["column"] not in schema]
    if missing:
        raise EngineError(
            "missing_features",
            f"The dataset lacks features the model was trained on: {missing}.",
            {"missing": missing},
        )
    for f in mv.feature_schema:
        if f["kind"] == "numeric" and schema[f["column"]].logical_type not in NUMERIC_TYPES:
            raise EngineError(
                "feature_type_mismatch",
                f"'{f['column']}' was numeric in training but is "
                f"{schema[f['column']].logical_type.value} here.",
                {"column": f["column"]},
            )
    for k in body.keep_columns:
        if k not in schema:
            raise EngineError(
                "unknown_column", f"Column '{k[:64]}' does not exist.", {"column": k[:64]}
            )
    job = jobq.enqueue(
        session,
        project_id=mv.project_id,
        kind="model.predict",
        payload={
            "model_version_id": mv.id,
            "dataset_version_id": version.id,
            "keep_columns": body.keep_columns,
        },
        parameters={"model_version_id": mv.id, "keep_columns": body.keep_columns},
        input_manifest={
            "model_version_id": mv.id,
            "model_artifact_id": mv.model_artifact_id,
            "dataset_version_id": version.id,
            "digest": version.digest,
        },
    )
    session.commit()
    return JobOut.model_validate(job)


@router.get("/models/{model_id}/predictions", response_model=Page[ModelPredictionOut])
def list_predictions(
    model_id: Id, session: SessionDep, page: PageParams
) -> Page[ModelPredictionOut]:
    if session.get(ModelVersion, model_id) is None:
        raise not_found("model")
    where = [ModelPrediction.model_version_id == model_id]
    total = session.scalar(select(func.count()).select_from(ModelPrediction).where(*where)) or 0
    rows = session.scalars(
        select(ModelPrediction)
        .where(*where)
        .order_by(ModelPrediction.created_at.desc())
        .limit(page.limit)
        .offset(page.offset)
    ).all()
    return Page(
        items=[ModelPredictionOut.model_validate(r) for r in rows],
        total=total,
        limit=page.limit,
        offset=page.offset,
    )
