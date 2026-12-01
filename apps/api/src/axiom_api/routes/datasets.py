"""Uploads, CSV inspection, import enqueue, catalog, versions, preview and profiles."""

from __future__ import annotations

import re
import unicodedata
from pathlib import Path as FsPath
from typing import Annotated
from urllib.parse import unquote

import anyio
from fastapi import APIRouter, Depends, Header, Path, Query, Request
from fastapi.concurrency import run_in_threadpool
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from axiom_api import jobs as jobq
from axiom_api.errors import ApiError, not_found
from axiom_api.persistence.db import new_id, session_scope
from axiom_api.persistence.models import (
    Artifact,
    Dataset,
    DatasetVersion,
    Job,
    QualityReportRecord,
    Upload,
)
from axiom_api.routes.deps import UUID_PATTERN, PageParams
from axiom_api.schemas import (
    DatasetOut,
    DatasetVersionOut,
    ImportRequest,
    InspectRequest,
    JobOut,
    Page,
    PreviewOut,
    ProfileReportOut,
    QualityReportOut,
    RejectsOut,
    UploadOut,
)
from axiom_api.services.catalog import (
    artifact_out,
    dataset_out,
    ensure_dataset_name_free,
    get_artifact,
    get_dataset,
    get_project,
    get_upload,
    get_version,
    latest_profile,
    read_json_artifact,
    version_out,
)
from axiom_api.state import AppState, get_session, get_state
from axiom_engine.contracts.envelope import Notice
from axiom_engine.contracts.ingestion import SourceFormat, SourceInspection
from axiom_engine.contracts.profile import ProfileConfig, ProfileEnvelope, ScatterResult
from axiom_engine.contracts.quality import QualityConfig, QualityEnvelope
from axiom_engine.contracts.schema import DatasetSchema, quote_literal
from axiom_engine.errors import EngineError
from axiom_engine.execution.context import ExecutionContext
from axiom_engine.ingestion.service import EXTENSIONS, MEDIA_TYPES, detect_format, inspect_source
from axiom_engine.profiling.basic import json_scalar
from axiom_engine.profiling.scatter import MAX_POINTS_LIMIT, scatter_points
from axiom_engine.quality.basic import validate_rules

router = APIRouter(tags=["datasets"])
SessionDep = Annotated[Session, Depends(get_session)]
StateDep = Annotated[AppState, Depends(get_state)]
Id = Annotated[str, Path(pattern=UUID_PATTERN)]

_CTRL = re.compile(r"[\x00-\x1f\x7f]")


def sanitize_display_name(raw: str | None) -> str:
    """Display-only file name. Never used as a filesystem path."""
    name = unquote(raw or "").replace("\\", "/").rsplit("/", 1)[-1]
    name = unicodedata.normalize("NFC", _CTRL.sub("", name)).strip()
    return name[:255] or "upload"


def _inspect(state: AppState, path: FsPath, fmt: SourceFormat) -> SourceInspection:
    ctx = ExecutionContext(path.parent / "tmp", state.limits)
    return inspect_source(path, fmt, ctx)


# Recoverable inspection failures: keep the upload so the user can choose explicit options.
RECOVERABLE_INSPECTION = frozenset({"csv_unreadable", "xlsx_no_header", "xlsx_empty"})


@router.post("/projects/{project_id}/uploads", response_model=UploadOut, status_code=201)
async def upload_file(
    project_id: Id,
    request: Request,
    x_axiom_filename: Annotated[str | None, Header()] = None,
    content_length: Annotated[int | None, Header()] = None,
) -> UploadOut:
    """Stream raw file bytes (``application/octet-stream``) into staging.

    The size limit is enforced while streaming (and up front via Content-Length). The
    file's format is detected from its content (and must agree with the extension) and it
    is inspected before anything is committed.
    """
    state = get_state(request)
    with session_scope(state.sessions) as s:
        get_project(s, project_id)
    display_name = sanitize_display_name(x_axiom_filename)
    if FsPath(display_name).suffix.lower() not in EXTENSIONS:
        raise ApiError(
            415, "unsupported_format", "Supported files: .csv, .tsv, .txt, .xlsx and .parquet."
        )
    limit = state.settings.max_upload_bytes
    if content_length is not None and content_length > limit:
        raise ApiError(
            413,
            "upload_too_large",
            f"The file exceeds the limit of {limit} bytes.",
            {"max_bytes": limit},
        )
    staging = state.store.new_staging_dir()
    try:
        target = staging / "upload.bin"
        size = 0
        async with await anyio.open_file(target, "wb") as fh:
            async for chunk in request.stream():
                size += len(chunk)
                if size > limit:
                    raise ApiError(
                        413,
                        "upload_too_large",
                        f"The file exceeds the limit of {limit} bytes.",
                        {"max_bytes": limit},
                    )
                await fh.write(chunk)
        if size == 0:
            raise ApiError(422, "empty_file", "The file is empty.")
        fmt = detect_format(target, display_name)
        inspection: SourceInspection | None = None
        inspection_error: Notice | None = None
        try:
            inspection = await run_in_threadpool(_inspect, state, target, fmt)
        except EngineError as exc:
            if exc.code not in RECOVERABLE_INSPECTION:
                raise  # empty, binary, unsafe or unsupported container: never stored
            inspection_error = Notice(code=exc.code, message=exc.message)

        def _commit() -> UploadOut:
            with session_scope(state.sessions) as s:
                blob = state.store.commit_file(target)
                artifact = Artifact(
                    id=new_id(),
                    project_id=project_id,
                    kind="raw_source",
                    media_type=MEDIA_TYPES[fmt],
                    digest=blob.digest,
                    locator=blob.locator,
                    byte_size=blob.byte_size,
                )
                s.add(artifact)
                s.flush()
                upload = Upload(
                    id=new_id(),
                    project_id=project_id,
                    artifact_id=artifact.id,
                    display_name=display_name,
                    source_format=fmt.value,
                )
                s.add(upload)
                s.flush()
                return UploadOut(
                    id=upload.id,
                    project_id=project_id,
                    display_name=display_name,
                    byte_size=blob.byte_size,
                    digest=blob.digest,
                    source_format=fmt,
                    created_at=upload.created_at,
                    inspection=inspection,
                    inspection_error=inspection_error,
                )

        return await run_in_threadpool(_commit)
    finally:
        state.store.remove_staging_dir(staging)


@router.post("/uploads/{upload_id}/inspect", response_model=SourceInspection)
def reinspect_upload(
    upload_id: Id, body: InspectRequest, session: SessionDep, state: StateDep
) -> SourceInspection:
    """Re-run inspection with explicit options (CSV dialect or XLSX sheet/header row)."""
    upload = get_upload(session, upload_id)
    fmt = SourceFormat(upload.source_format)
    if (body.dialect and fmt is not SourceFormat.CSV) or (
        body.xlsx and fmt is not SourceFormat.XLSX
    ):
        raise ApiError(
            422, "options_format_mismatch", f"Options do not apply to {fmt.value} files."
        )
    artifact = get_artifact(session, upload.artifact_id)
    path = state.store.resolve(artifact.locator)
    staging = state.store.new_staging_dir()
    try:
        ctx = ExecutionContext(staging, state.limits)
        return inspect_source(path, fmt, ctx, dialect=body.dialect, xlsx=body.xlsx)
    finally:
        state.store.remove_staging_dir(staging)


@router.post("/projects/{project_id}/datasets/import", response_model=JobOut, status_code=202)
def import_dataset(project_id: Id, body: ImportRequest, session: SessionDep) -> JobOut:
    get_project(session, project_id)
    upload = get_upload(session, body.upload_id, project_id)
    if body.options.format.value != upload.source_format:
        raise ApiError(
            422,
            "options_format_mismatch",
            f"The upload is {upload.source_format}; options are for {body.options.format.value}.",
        )
    if body.dataset_name is not None:
        ensure_dataset_name_free(session, project_id, body.dataset_name)
    else:
        if not (body.dataset_id is not None):
            raise RuntimeError("invariant violated: body.dataset_id is not None")
        dataset = get_dataset(session, body.dataset_id)
        if dataset.project_id != project_id:
            raise not_found("dataset")
    payload = {
        "upload_id": upload.id,
        "dataset_name": body.dataset_name,
        "dataset_id": body.dataset_id,
        "options": body.options.model_dump(mode="json"),
    }
    job = jobq.enqueue(
        session,
        project_id=project_id,
        kind="dataset.import",
        payload=payload,
        parameters={"options": payload["options"]},
        input_manifest={"upload_id": upload.id, "raw_artifact_id": upload.artifact_id},
    )
    session.commit()
    return JobOut.model_validate(job)


@router.get("/projects/{project_id}/datasets", response_model=Page[DatasetOut])
def list_datasets(project_id: Id, session: SessionDep, page: PageParams) -> Page[DatasetOut]:
    get_project(session, project_id)
    base = select(Dataset).where(Dataset.project_id == project_id, Dataset.archived_at.is_(None))
    total = session.scalar(select(func.count()).select_from(base.subquery())) or 0
    rows = session.scalars(
        base.order_by(Dataset.created_at.desc(), Dataset.id).limit(page.limit).offset(page.offset)
    ).all()
    return Page[DatasetOut](
        items=[dataset_out(session, d) for d in rows],
        total=total,
        limit=page.limit,
        offset=page.offset,
    )


@router.get("/datasets/{dataset_id}", response_model=DatasetOut)
def read_dataset(dataset_id: Id, session: SessionDep) -> DatasetOut:
    return dataset_out(session, get_dataset(session, dataset_id))


@router.get("/datasets/{dataset_id}/versions", response_model=list[DatasetVersionOut])
def list_versions(dataset_id: Id, session: SessionDep) -> list[DatasetVersionOut]:
    get_dataset(session, dataset_id)
    rows = session.scalars(
        select(DatasetVersion)
        .where(DatasetVersion.dataset_id == dataset_id)
        .order_by(DatasetVersion.version_number.desc())
    ).all()
    return [version_out(session, v) for v in rows]


@router.get("/dataset-versions/{version_id}", response_model=DatasetVersionOut)
def read_version(version_id: Id, session: SessionDep) -> DatasetVersionOut:
    version, _ = get_version(session, version_id)
    return version_out(session, version)


@router.get("/dataset-versions/{version_id}/schema", response_model=DatasetSchema)
def read_schema(version_id: Id, session: SessionDep) -> DatasetSchema:
    version, _ = get_version(session, version_id)
    return DatasetSchema.model_validate(version.schema_json)


@router.get("/dataset-versions/{version_id}/preview", response_model=PreviewOut)
def preview(
    version_id: Id,
    session: SessionDep,
    state: StateDep,
    offset: Annotated[int, Query(ge=0)] = 0,
    limit: Annotated[int | None, Query(ge=1)] = None,
) -> PreviewOut:
    settings = state.settings
    lim = limit or settings.preview_default_rows
    if lim > settings.preview_max_rows:
        raise ApiError(
            422,
            "preview_limit_exceeded",
            f"At most {settings.preview_max_rows} preview rows can be requested.",
        )
    version, _ = get_version(session, version_id)
    schema = DatasetSchema.model_validate(version.schema_json)
    artifact = get_artifact(session, version.normalized_artifact_id)
    path = state.store.resolve(artifact.locator)
    staging = state.store.new_staging_dir()
    try:
        ctx = ExecutionContext(staging, state.limits)
        with ctx.connect() as con:
            rows = con.execute(
                f"SELECT * EXCLUDE (file_row_number) FROM read_parquet("
                f"{quote_literal(str(path))}, file_row_number=true) "
                f"ORDER BY file_row_number LIMIT {lim} OFFSET {offset}"
            ).fetchall()
    finally:
        state.store.remove_staging_dir(staging)
    return PreviewOut(
        dataset_version_id=version.id,
        columns=[c.name for c in schema.columns],
        logical_types=[c.logical_type.value for c in schema.columns],
        rows=[[json_scalar(v) for v in r] for r in rows],
        offset=offset,
        limit=lim,
        total_rows=version.row_count,
    )


@router.get("/dataset-versions/{version_id}/rejects", response_model=RejectsOut)
def rejects(version_id: Id, session: SessionDep, state: StateDep) -> RejectsOut:
    version, _ = get_version(session, version_id)
    if not version.rejects_artifact_id:
        return RejectsOut(
            dataset_version_id=version.id,
            rejected_line_count=0,
            evidence_truncated=False,
            line_numbering="1-based physical line in the source file, header included",
            rows=[],
        )
    data = read_json_artifact(state.store, get_artifact(session, version.rejects_artifact_id))
    return RejectsOut(
        dataset_version_id=version.id,
        rejected_line_count=int(data["rejected_line_count"]),
        evidence_truncated=bool(data["evidence_truncated"]),
        line_numbering=str(data["line_numbering"]),
        rows=list(data["rows"]),
    )


@router.get("/dataset-versions/{version_id}/profile", response_model=ProfileReportOut)
def read_profile(version_id: Id, session: SessionDep, state: StateDep) -> ProfileReportOut:
    version, _ = get_version(session, version_id)
    report = latest_profile(session, version.id)
    if report is None:
        raise ApiError(404, "profile_not_found", "No profile has been computed for this version.")
    artifact = get_artifact(session, report.artifact_id)
    envelope = ProfileEnvelope.model_validate(read_json_artifact(state.store, artifact))
    csv_art = get_artifact(session, report.csv_artifact_id) if report.csv_artifact_id else None
    html_art = get_artifact(session, report.html_artifact_id) if report.html_artifact_id else None
    return ProfileReportOut(
        id=report.id,
        dataset_version_id=version.id,
        run_id=report.run_id,
        created_at=report.created_at,
        artifact=artifact_out(artifact),
        csv_artifact=artifact_out(csv_art) if csv_art else None,
        html_artifact=artifact_out(html_art) if html_art else None,
        envelope=envelope,
    )


@router.post("/dataset-versions/{version_id}/quality-runs", response_model=JobOut, status_code=202)
def run_quality(version_id: Id, config: QualityConfig, session: SessionDep) -> JobOut:
    version, dataset = get_version(session, version_id)
    validate_rules(DatasetSchema.model_validate(version.schema_json), config)  # 422 early
    job = jobq.enqueue(
        session,
        project_id=dataset.project_id,
        kind="dataset.quality",
        payload={"dataset_version_id": version.id, "config": config.model_dump(mode="json")},
        parameters=config.model_dump(mode="json"),
        input_manifest={
            "dataset_version_id": version.id,
            "normalized_artifact_id": version.normalized_artifact_id,
            "digest": version.digest,
        },
    )
    session.commit()
    return JobOut.model_validate(job)


@router.get("/dataset-versions/{version_id}/quality", response_model=QualityReportOut)
def read_quality(version_id: Id, session: SessionDep, state: StateDep) -> QualityReportOut:
    version, _ = get_version(session, version_id)
    report = session.scalars(
        select(QualityReportRecord)
        .where(QualityReportRecord.dataset_version_id == version.id)
        .order_by(QualityReportRecord.created_at.desc(), QualityReportRecord.id.desc())
        .limit(1)
    ).first()
    if report is None:
        raise ApiError(
            404, "quality_not_found", "No quality checks have been run for this version."
        )
    artifact = get_artifact(session, report.artifact_id)
    return QualityReportOut(
        id=report.id,
        dataset_version_id=version.id,
        run_id=report.run_id,
        created_at=report.created_at,
        artifact=artifact_out(artifact),
        csv_artifact=artifact_out(get_artifact(session, report.csv_artifact_id)),
        envelope=QualityEnvelope.model_validate(read_json_artifact(state.store, artifact)),
    )


@router.get("/dataset-versions/{version_id}/scatter", response_model=ScatterResult)
def scatter(
    version_id: Id,
    *,
    session: SessionDep,
    state: StateDep,
    x: Annotated[str, Query(min_length=1, max_length=128)],
    y: Annotated[str, Query(min_length=1, max_length=128)],
    max_points: Annotated[int, Query(ge=1, le=MAX_POINTS_LIMIT)] = 2000,
) -> ScatterResult:
    """Bounded scatter points (seeded sample when pairs exceed max_points)."""
    version, _ = get_version(session, version_id)
    schema = DatasetSchema.model_validate(version.schema_json)
    path = state.store.resolve(get_artifact(session, version.normalized_artifact_id).locator)
    staging = state.store.new_staging_dir()
    try:
        ctx = ExecutionContext(staging, state.limits)
        return scatter_points(path, schema, x, y, ctx, max_points=max_points)
    finally:
        state.store.remove_staging_dir(staging)


@router.post("/dataset-versions/{version_id}/profile-runs", response_model=JobOut, status_code=202)
def run_profile(version_id: Id, config: ProfileConfig, session: SessionDep) -> JobOut:
    version, dataset = get_version(session, version_id)
    job = enqueue_profile(session, dataset.project_id, version, config)
    session.commit()
    return JobOut.model_validate(job)


def enqueue_profile(
    session: Session, project_id: str, version: DatasetVersion, config: ProfileConfig
) -> Job:
    return jobq.enqueue(
        session,
        project_id=project_id,
        kind="dataset.profile",
        payload={"dataset_version_id": version.id, "config": config.model_dump(mode="json")},
        parameters=config.model_dump(mode="json"),
        input_manifest={
            "dataset_version_id": version.id,
            "normalized_artifact_id": version.normalized_artifact_id,
            "digest": version.digest,
        },
    )
