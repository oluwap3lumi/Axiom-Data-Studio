"""Project-scoped lookups, DTO builders and artifact/version commit operations."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from axiom_api.errors import ApiError, not_found
from axiom_api.persistence.db import new_id
from axiom_api.persistence.models import (
    Artifact,
    Dataset,
    DatasetVersion,
    Job,
    ProfileReport,
    Project,
    Upload,
)
from axiom_api.schemas import ArtifactOut, DatasetOut, DatasetVersionOut
from axiom_engine.contracts.envelope import Notice
from axiom_engine.contracts.schema import DatasetSchema
from axiom_engine.storage.local import LocalArtifactStore, StoredBlob


def name_key(name: str) -> str:
    return name.casefold()


def get_project(session: Session, project_id: str) -> Project:
    project = session.get(Project, project_id)
    if project is None or project.archived_at is not None:
        raise not_found("project")
    return project


def get_dataset(session: Session, dataset_id: str) -> Dataset:
    dataset = session.get(Dataset, dataset_id)
    if dataset is None or dataset.archived_at is not None:
        raise not_found("dataset")
    get_project(session, dataset.project_id)
    return dataset


def get_version(session: Session, version_id: str) -> tuple[DatasetVersion, Dataset]:
    version = session.get(DatasetVersion, version_id)
    if version is None:
        raise not_found("dataset_version")
    return version, get_dataset(session, version.dataset_id)


def get_job(session: Session, job_id: str) -> Job:
    job = session.get(Job, job_id)
    if job is None:
        raise not_found("job")
    get_project(session, job.project_id)
    return job


def get_artifact(session: Session, artifact_id: str) -> Artifact:
    artifact = session.get(Artifact, artifact_id)
    if artifact is None:
        raise not_found("artifact")
    get_project(session, artifact.project_id)
    return artifact


def get_upload(session: Session, upload_id: str, project_id: str | None = None) -> Upload:
    upload = session.get(Upload, upload_id)
    if upload is None or (project_id is not None and upload.project_id != project_id):
        raise not_found("upload")
    get_project(session, upload.project_id)
    return upload


def artifact_out(a: Artifact) -> ArtifactOut:
    return ArtifactOut.model_validate(a)


def version_out(session: Session, v: DatasetVersion) -> DatasetVersionOut:
    raw = session.get(Artifact, v.raw_artifact_id)
    norm = session.get(Artifact, v.normalized_artifact_id)
    rej = session.get(Artifact, v.rejects_artifact_id) if v.rejects_artifact_id else None
    upload = session.get(Upload, v.upload_id) if v.upload_id else None
    if not (raw is not None and norm is not None):
        raise RuntimeError("invariant violated: raw is not None and norm is not None")
    return DatasetVersionOut(
        id=v.id,
        dataset_id=v.dataset_id,
        version_number=v.version_number,
        parent_version_id=v.parent_version_id,
        digest=v.digest,
        dataset_schema=DatasetSchema.model_validate(v.schema_json),
        row_count=v.row_count,
        rejected_line_count=v.rejected_line_count,
        source_format=v.source_format,
        source_display_name=upload.display_name if upload else None,
        import_options=v.import_options,
        warnings=[Notice.model_validate(w) for w in v.warnings],
        import_run_id=v.import_run_id,
        raw_artifact=artifact_out(raw),
        normalized_artifact=artifact_out(norm),
        rejects_artifact=artifact_out(rej) if rej else None,
        created_at=v.created_at,
    )


def dataset_out(session: Session, d: Dataset) -> DatasetOut:
    latest = session.get(DatasetVersion, d.latest_version_id) if d.latest_version_id else None
    count = session.scalar(
        select(func.count()).select_from(DatasetVersion).where(DatasetVersion.dataset_id == d.id)
    )
    return DatasetOut(
        id=d.id,
        project_id=d.project_id,
        name=d.name,
        created_at=d.created_at,
        latest_version=version_out(session, latest) if latest else None,
        version_count=int(count or 0),
    )


def add_artifact(
    session: Session,
    store: LocalArtifactStore,
    *,
    project_id: str,
    path: Path,
    kind: str,
    media_type: str,
    run_id: str | None,
) -> Artifact:
    return add_blob_artifact(
        session,
        project_id=project_id,
        blob=store.commit_file(path),
        kind=kind,
        media_type=media_type,
        run_id=run_id,
    )


def add_blob_artifact(
    session: Session,
    *,
    project_id: str,
    blob: StoredBlob,
    kind: str,
    media_type: str,
    run_id: str | None,
) -> Artifact:
    """Record an artifact row for a blob already placed in the store."""
    artifact = Artifact(
        id=new_id(),
        project_id=project_id,
        kind=kind,
        media_type=media_type,
        digest=blob.digest,
        locator=blob.locator,
        byte_size=blob.byte_size,
        produced_by_run_id=run_id,
    )
    session.add(artifact)
    session.flush()
    return artifact


def read_json_artifact(store: LocalArtifactStore, artifact: Artifact) -> Any:
    path = store.resolve(artifact.locator)
    return json.loads(path.read_text(encoding="utf-8"))


def latest_profile(session: Session, version_id: str) -> ProfileReport | None:
    return session.scalars(
        select(ProfileReport)
        .where(ProfileReport.dataset_version_id == version_id)
        .order_by(ProfileReport.created_at.desc(), ProfileReport.id.desc())
        .limit(1)
    ).first()


def ensure_dataset_name_free(session: Session, project_id: str, name: str) -> None:
    exists = session.scalar(
        select(Dataset.id).where(
            Dataset.project_id == project_id, Dataset.name_key == name_key(name)
        )
    )
    if exists:
        raise ApiError(409, "dataset_name_conflict", "A dataset with this name already exists.")
