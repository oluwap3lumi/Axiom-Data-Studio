"""Read-only SQL workspace over approved, pinned dataset versions (local use only)."""

from __future__ import annotations

from pathlib import Path as FsPath
from typing import Annotated

from fastapi import APIRouter, Depends, Path
from sqlalchemy.orm import Session

from axiom_api.errors import ApiError
from axiom_api.jobs import JobState
from axiom_api.persistence.db import new_id, utcnow
from axiom_api.persistence.models import Run
from axiom_api.routes.deps import UUID_PATTERN
from axiom_api.schemas import QueryRunOut, QueryRunRequest
from axiom_api.services.catalog import get_artifact, get_project, get_version
from axiom_api.state import AppState, get_session, get_state
from axiom_engine.environment import environment_fingerprint, environment_hash
from axiom_engine.errors import EngineError
from axiom_engine.sql_workspace.policy import check_query
from axiom_engine.sql_workspace.runner import QueryLimits, run_query

router = APIRouter(tags=["sql"])
STATUS = {
    "sql_rejected": 422,
    "sql_parse_error": 422,
    "query_failed": 422,
    "table_too_large": 413,
    "query_timeout": 408,
}


@router.post("/projects/{project_id}/query-runs", response_model=QueryRunOut)
def query_run(
    project_id: Annotated[str, Path(pattern=UUID_PATTERN)],
    body: QueryRunRequest,
    session: Annotated[Session, Depends(get_session)],
    state: Annotated[AppState, Depends(get_state)],
) -> QueryRunOut:
    get_project(session, project_id)
    aliases = [t.alias for t in body.tables]
    if len(set(aliases)) != len(aliases):
        raise ApiError(422, "duplicate_alias", "Each table alias must be unique.")
    paths: dict[str, FsPath] = {}
    manifest: dict[str, dict[str, str]] = {}
    for t in body.tables:
        version, dataset = get_version(session, t.dataset_version_id)
        if dataset.project_id != project_id:
            raise ApiError(404, "dataset_version_not_found", "The dataset version was not found.")
        paths[t.alias] = state.store.resolve(
            get_artifact(session, version.normalized_artifact_id).locator
        )
        manifest[t.alias] = {"dataset_version_id": version.id, "digest": version.digest}
    env = environment_fingerprint()
    run = Run(
        id=new_id(),
        project_id=project_id,
        kind="sql.query",
        status=JobState.RUNNING,
        parameters={"sql": body.sql, "max_rows": body.max_rows, "timeout_s": body.timeout_s},
        input_manifest={"tables": manifest},
        environment=env,
        environment_hash=environment_hash(env),
        started_at=utcnow(),
    )
    session.add(run)
    session.commit()
    try:
        checked = check_query(body.sql, set(paths))
        result = run_query(
            checked.sql,
            {a: p for a, p in paths.items() if a in checked.relations},
            QueryLimits(max_rows=body.max_rows, timeout_s=body.timeout_s),
        )
    except EngineError as exc:
        run.status = JobState.FAILED
        run.error_code, run.error_message, run.finished_at = exc.code, exc.message, utcnow()
        session.commit()
        raise ApiError(
            STATUS.get(exc.code, 422), exc.code, exc.message, {**exc.details, "run_id": run.id}
        ) from exc
    run.status = JobState.SUCCEEDED
    run.parameters = {**run.parameters, "normalized_sql": checked.sql}
    run.finished_at = utcnow()
    session.commit()
    return QueryRunOut(
        run_id=run.id,
        sql=checked.sql,
        columns=result.columns,
        physical_types=result.physical_types,
        rows=result.rows,
        row_count=len(result.rows),
        truncated=result.truncated,
        elapsed_ms=result.elapsed_ms,
        tables={a: m["dataset_version_id"] for a, m in manifest.items()},
    )
