"""Read-only connectors (P8.4): secrets, connections, health checks and dataset sources.

Secrets are write-only through the API: their values are encrypted at rest (see
``axiom_api.secrets_store``) and never returned. Creating or changing a secret or a
connection needs the project owner role, because a connection decides which host receives a
secret; editors can check connections and run loads. Loads run in the runner as
``connector.load`` jobs and create new dataset versions (never in-place edits).
"""

from __future__ import annotations

import datetime as dt
from typing import Annotated, Any

from fastapi import APIRouter, Depends, Path
from pydantic import BaseModel, ConfigDict, Field, TypeAdapter
from sqlalchemy import select
from sqlalchemy.orm import Session

from axiom_api import jobs as jobq
from axiom_api import secrets_store
from axiom_api.connectors import connection_port, net_policy
from axiom_api.connectors.contracts import (
    ConnectionConfig,
    LoadSpec,
    RestConfig,
    RestSource,
    Source,
    TableSource,
)
from axiom_api.errors import ApiError, not_found
from axiom_api.persistence.db import new_id, utcnow
from axiom_api.persistence.models import (
    Connection,
    ConnectorSecret,
    Dataset,
    DatasetSource,
    Job,
)
from axiom_api.routes.deps import UUID_PATTERN
from axiom_api.schemas import JobOut
from axiom_api.services.catalog import get_project, name_key
from axiom_api.state import AppState, get_session, get_state
from axiom_engine.errors import EngineError

router = APIRouter(tags=["connectors"])
SessionDep = Annotated[Session, Depends(get_session)]
StateDep = Annotated[AppState, Depends(get_state)]
Id = Annotated[str, Path(pattern=UUID_PATTERN)]
CONFIG: TypeAdapter[Any] = TypeAdapter(ConnectionConfig)
ACTIVE = (jobq.JobState.QUEUED, jobq.JobState.RUNNING)


# --- contracts ------------------------------------------------------------------------------
class SecretIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str = Field(min_length=1, max_length=120)
    value: str = Field(min_length=1, max_length=16384, repr=False)


class SecretValueIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    value: str = Field(min_length=1, max_length=16384, repr=False)


class SecretOut(BaseModel):
    """A stored secret. The value is never returned."""

    id: str
    project_id: str
    name: str
    created_at: dt.datetime
    updated_at: dt.datetime
    used_by: list[str] = Field(description="Names of connections that use this secret.")


class ConnectionIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str = Field(min_length=1, max_length=120)
    config: ConnectionConfig
    secret_id: str | None = Field(default=None, pattern=UUID_PATTERN)


class ConnectionOut(BaseModel):
    id: str
    project_id: str
    name: str
    kind: str
    config: ConnectionConfig
    secret_id: str | None
    secret_name: str | None
    health_status: str = Field(description="unchecked, ok or failed")
    health_checked_at: dt.datetime | None
    health_detail: dict[str, Any] | None
    created_at: dt.datetime
    updated_at: dt.datetime


class DatasetSourceIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    dataset_name: str = Field(min_length=1, max_length=120)
    source: Source
    load: LoadSpec = Field(default_factory=LoadSpec)


class DatasetSourceOut(BaseModel):
    id: str
    project_id: str
    connection_id: str
    connection_name: str
    dataset_name: str
    dataset_id: str | None
    source: Source
    load: LoadSpec
    last_version_id: str | None
    watermark: dict[str, Any] | None
    last_load_at: dt.datetime | None
    created_at: dt.datetime
    active_job_id: str | None


# --- helpers --------------------------------------------------------------------------------
def _secret(session: Session, secret_id: str, project_id: str) -> ConnectorSecret:
    row = session.get(ConnectorSecret, secret_id)
    if row is None or row.project_id != project_id:
        raise not_found("secret")
    return row


def _secret_out(session: Session, row: ConnectorSecret) -> SecretOut:
    used = session.scalars(
        select(Connection.name).where(Connection.secret_id == row.id).order_by(Connection.name)
    ).all()
    return SecretOut(
        id=row.id,
        project_id=row.project_id,
        name=row.name,
        created_at=row.created_at,
        updated_at=row.updated_at,
        used_by=list(used),
    )


def _connection(session: Session, connection_id: str) -> Connection:
    conn = session.get(Connection, connection_id)
    if conn is None:
        raise not_found("connection")
    get_project(session, conn.project_id)
    return conn


def _connection_out(session: Session, conn: Connection) -> ConnectionOut:
    secret = session.get(ConnectorSecret, conn.secret_id) if conn.secret_id else None
    return ConnectionOut(
        id=conn.id,
        project_id=conn.project_id,
        name=conn.name,
        kind=conn.kind,
        config=CONFIG.validate_python(conn.config),
        secret_id=conn.secret_id,
        secret_name=secret.name if secret else None,
        health_status=conn.health_status,
        health_checked_at=conn.health_checked_at,
        health_detail=conn.health_detail,
        created_at=conn.created_at,
        updated_at=conn.updated_at,
    )


def _active_load(session: Session, project_id: str, source_id: str) -> Job | None:
    jobs = session.scalars(
        select(Job).where(
            Job.project_id == project_id,
            Job.kind == "connector.load",
            Job.state.in_([s.value for s in ACTIVE]),
        )
    ).all()
    return next((j for j in jobs if j.payload.get("dataset_source_id") == source_id), None)


def _source_out(session: Session, row: DatasetSource) -> DatasetSourceOut:
    conn = session.get(Connection, row.connection_id)
    active = _active_load(session, row.project_id, row.id)
    return DatasetSourceOut(
        id=row.id,
        project_id=row.project_id,
        connection_id=row.connection_id,
        connection_name=conn.name if conn else "(deleted)",
        dataset_name=row.dataset_name,
        dataset_id=row.dataset_id,
        source=TypeAdapter(Source).validate_python(row.source),
        load=LoadSpec.model_validate(row.load),
        last_version_id=row.last_version_id,
        watermark=row.watermark,
        last_load_at=row.last_load_at,
        created_at=row.created_at,
        active_job_id=active.id if active else None,
    )


def _check_target(state: AppState, config: Any) -> None:
    """Refuse targets this deployment never connects to, before anything is stored. The
    runner checks again at every connection (addresses can change)."""
    host = config.host if not isinstance(config, RestConfig) else _rest_host(config)
    net_policy(state.settings).check(host, connection_port(config.model_dump(mode="json")))


def _rest_host(config: RestConfig) -> str:
    from urllib.parse import urlsplit  # noqa: PLC0415

    return urlsplit(config.base_url).hostname or ""


def _encrypt(state: AppState, secret_id: str, project_id: str, value: str) -> tuple[bytes, str]:
    key = secrets_store.load_key(state.settings, create=True)
    return secrets_store.encrypt(key, secret_id, project_id, value)


# --- secrets --------------------------------------------------------------------------------
@router.post("/projects/{project_id}/secrets", response_model=SecretOut, status_code=201)
def create_secret(
    project_id: Id, body: SecretIn, session: SessionDep, state: StateDep
) -> SecretOut:
    get_project(session, project_id)
    key = name_key(body.name)
    if session.scalar(
        select(ConnectorSecret.id).where(
            ConnectorSecret.project_id == project_id, ConnectorSecret.name_key == key
        )
    ):
        raise ApiError(409, "secret_name_taken", "A secret with this name already exists.")
    secret_id = new_id()
    blob, key_id = _encrypt(state, secret_id, project_id, body.value)
    row = ConnectorSecret(
        id=secret_id,
        project_id=project_id,
        name=body.name,
        name_key=key,
        ciphertext=blob,
        key_id=key_id,
    )
    session.add(row)
    session.commit()
    return _secret_out(session, row)


@router.get("/projects/{project_id}/secrets", response_model=list[SecretOut])
def list_secrets(project_id: Id, session: SessionDep) -> list[SecretOut]:
    get_project(session, project_id)
    rows = session.scalars(
        select(ConnectorSecret)
        .where(ConnectorSecret.project_id == project_id)
        .order_by(ConnectorSecret.name_key)
    ).all()
    return [_secret_out(session, r) for r in rows]


@router.post("/secrets/{secret_id}/rotate", response_model=SecretOut)
def rotate_secret(
    secret_id: Id, body: SecretValueIn, session: SessionDep, state: StateDep
) -> SecretOut:
    row = session.get(ConnectorSecret, secret_id)
    if row is None:
        raise not_found("secret")
    get_project(session, row.project_id)
    row.ciphertext, row.key_id = _encrypt(state, row.id, row.project_id, body.value)
    row.updated_at = utcnow()
    session.commit()
    return _secret_out(session, row)


# --- connections ----------------------------------------------------------------------------
@router.post("/projects/{project_id}/connections", response_model=ConnectionOut, status_code=201)
def create_connection(
    project_id: Id, body: ConnectionIn, session: SessionDep, state: StateDep
) -> ConnectionOut:
    get_project(session, project_id)
    if body.secret_id is not None:
        _secret(session, body.secret_id, project_id)
    key = name_key(body.name)
    if session.scalar(
        select(Connection.id).where(Connection.project_id == project_id, Connection.name_key == key)
    ):
        raise ApiError(409, "connection_name_taken", "A connection with this name already exists.")
    _check_target(state, body.config)
    conn = Connection(
        id=new_id(),
        project_id=project_id,
        name=body.name,
        name_key=key,
        kind=body.config.kind,
        config=body.config.model_dump(mode="json"),
        secret_id=body.secret_id,
    )
    session.add(conn)
    session.commit()
    return _connection_out(session, conn)


@router.get("/projects/{project_id}/connections", response_model=list[ConnectionOut])
def list_connections(project_id: Id, session: SessionDep) -> list[ConnectionOut]:
    get_project(session, project_id)
    rows = session.scalars(
        select(Connection).where(Connection.project_id == project_id).order_by(Connection.name_key)
    ).all()
    return [_connection_out(session, r) for r in rows]


@router.get("/connections/{connection_id}", response_model=ConnectionOut)
def get_connection(connection_id: Id, session: SessionDep) -> ConnectionOut:
    return _connection_out(session, _connection(session, connection_id))


@router.post("/connections/{connection_id}/check", response_model=JobOut, status_code=202)
def check_connection(connection_id: Id, session: SessionDep) -> JobOut:
    conn = _connection(session, connection_id)
    job = jobq.enqueue(
        session,
        project_id=conn.project_id,
        kind="connector.check",
        payload={"connection_id": conn.id},
        input_manifest={"connection_id": conn.id, "kind": conn.kind},
    )
    session.commit()
    return JobOut.model_validate(job)


# --- dataset sources ------------------------------------------------------------------------
@router.post(
    "/connections/{connection_id}/dataset-sources",
    response_model=DatasetSourceOut,
    status_code=201,
)
def create_dataset_source(
    connection_id: Id, body: DatasetSourceIn, session: SessionDep
) -> DatasetSourceOut:
    conn = _connection(session, connection_id)
    wants_rest = conn.kind == "rest"
    if wants_rest and not isinstance(body.source, RestSource):
        raise EngineError("source_invalid", "A REST connection needs a REST source.")
    if not wants_rest and not isinstance(body.source, TableSource):
        raise EngineError("source_invalid", "A database connection needs a table source.")
    if (
        wants_rest
        and body.load.mode == "incremental"
        and not (isinstance(body.source, RestSource) and body.source.since_param)
    ):
        raise EngineError(
            "source_invalid",
            "An incremental REST load needs since_param: the query parameter the API "
            "filters by (Axiom sends the last watermark in it).",
        )
    key = name_key(body.dataset_name)
    taken = session.scalar(
        select(Dataset.id).where(Dataset.project_id == conn.project_id, Dataset.name_key == key)
    ) or any(
        name_key(n) == key
        for n in session.scalars(
            select(DatasetSource.dataset_name).where(DatasetSource.project_id == conn.project_id)
        )
    )
    if taken:
        raise ApiError(409, "dataset_name_taken", "A dataset with this name already exists.")
    row = DatasetSource(
        id=new_id(),
        project_id=conn.project_id,
        connection_id=conn.id,
        dataset_name=body.dataset_name,
        source=body.source.model_dump(mode="json"),
        load=body.load.model_dump(mode="json"),
    )
    session.add(row)
    session.commit()
    return _source_out(session, row)


@router.get("/projects/{project_id}/dataset-sources", response_model=list[DatasetSourceOut])
def list_dataset_sources(project_id: Id, session: SessionDep) -> list[DatasetSourceOut]:
    get_project(session, project_id)
    rows = session.scalars(
        select(DatasetSource)
        .where(DatasetSource.project_id == project_id)
        .order_by(DatasetSource.created_at)
    ).all()
    return [_source_out(session, r) for r in rows]


@router.get("/dataset-sources/{source_id}", response_model=DatasetSourceOut)
def get_dataset_source(source_id: Id, session: SessionDep) -> DatasetSourceOut:
    row = session.get(DatasetSource, source_id)
    if row is None:
        raise not_found("dataset_source")
    get_project(session, row.project_id)
    return _source_out(session, row)


@router.post("/dataset-sources/{source_id}/runs", response_model=JobOut, status_code=202)
def run_dataset_source(source_id: Id, session: SessionDep) -> JobOut:
    """Queue a load. While one is queued or running for this source, that job is returned
    instead of a second one (two loads of one source would race on its watermark)."""
    row = session.get(DatasetSource, source_id)
    if row is None:
        raise not_found("dataset_source")
    get_project(session, row.project_id)
    active = _active_load(session, row.project_id, row.id)
    if active is not None:
        return JobOut.model_validate(active)
    job = jobq.enqueue(
        session,
        project_id=row.project_id,
        kind="connector.load",
        payload={"dataset_source_id": row.id},
        parameters={"source": row.source, "load": row.load},
        input_manifest={
            "connection_id": row.connection_id,
            "previous_version_id": row.last_version_id,
            "watermark": row.watermark,
        },
    )
    session.commit()
    return JobOut.model_validate(job)
