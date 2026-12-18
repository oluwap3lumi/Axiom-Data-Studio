"""Workflow catalog, drafts, immutable revisions, validation, runs, node outputs, lineage."""

from __future__ import annotations

from typing import Annotated, Any

from fastapi import APIRouter, Depends, Path, Query, Response
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from axiom_api import jobs as jobq
from axiom_api.errors import ApiError, not_found
from axiom_api.persistence.db import new_id, utcnow
from axiom_api.persistence.models import (
    Artifact,
    Job,
    LineageEdge,
    NodeRun,
    Run,
    Workflow,
    WorkflowRevision,
)
from axiom_api.routes.deps import UUID_PATTERN, PageParams
from axiom_api.schemas import (
    DocumentBody,
    JobOut,
    LineageLink,
    LineageNode,
    LineageOut,
    NodeOutputOut,
    NodeRunOut,
    Page,
    PreviewOut,
    RevisionOut,
    RunRequest,
    SqlExportOut,
    WorkflowCreate,
    WorkflowOut,
)
from axiom_api.services.catalog import get_artifact, get_project, get_version, name_key
from axiom_api.services.workflows import schema_lookup, validate_for_project
from axiom_api.state import AppState, get_session, get_state
from axiom_engine.compiler.manifest import ManifestInput, PortableManifest
from axiom_engine.compiler.sql import emit_sql
from axiom_engine.contracts.schema import DatasetSchema, quote_literal
from axiom_engine.contracts.workflow import (
    NodeTypeInfo,
    ValidationReport,
    WorkflowDocument,
    WorkflowGraph,
)
from axiom_engine.environment import environment_fingerprint, environment_hash
from axiom_engine.execution.context import ExecutionContext
from axiom_engine.nodes import builtin_registry
from axiom_engine.profiling.basic import json_scalar

router = APIRouter(tags=["workflows"])
SessionDep = Annotated[Session, Depends(get_session)]
StateDep = Annotated[AppState, Depends(get_state)]
Id = Annotated[str, Path(pattern=UUID_PATTERN)]
EMPTY_DOC: dict[str, Any] = WorkflowDocument(graph=WorkflowGraph()).model_dump(mode="json")
MAX_LINEAGE_LINKS = 500


@router.get("/node-types", response_model=list[NodeTypeInfo])
def node_types() -> list[NodeTypeInfo]:
    """Versioned registry of built-in node types, ports and JSON config schemas."""
    return [d.describe() for d in builtin_registry().all()]


def _get_workflow(session: Session, workflow_id: str) -> Workflow:
    wf = session.get(Workflow, workflow_id)
    if wf is None or wf.archived_at is not None:
        raise not_found("workflow")
    get_project(session, wf.project_id)
    return wf


def _get_revision(session: Session, revision_id: str) -> tuple[WorkflowRevision, Workflow]:
    rev = session.get(WorkflowRevision, revision_id)
    if rev is None:
        raise not_found("workflow_revision")
    return rev, _get_workflow(session, rev.workflow_id)


def _revision_out(rev: WorkflowRevision, created: bool = True) -> RevisionOut:
    return RevisionOut(
        id=rev.id,
        workflow_id=rev.workflow_id,
        version_number=rev.version_number,
        graph_digest=rev.graph_digest,
        document=WorkflowDocument(
            graph=WorkflowGraph.model_validate(rev.graph_json), layout=rev.layout_json
        ),
        created_at=rev.created_at,
        created=created,
    )


def _workflow_out(session: Session, wf: Workflow) -> WorkflowOut:
    latest = session.get(WorkflowRevision, wf.latest_revision_id) if wf.latest_revision_id else None
    count = session.scalar(
        select(func.count())
        .select_from(WorkflowRevision)
        .where(WorkflowRevision.workflow_id == wf.id)
    )
    return WorkflowOut(
        id=wf.id,
        project_id=wf.project_id,
        name=wf.name,
        description=wf.description,
        draft=WorkflowDocument.model_validate(wf.draft_json),
        latest_revision=_revision_out(latest) if latest else None,
        revision_count=int(count or 0),
        created_at=wf.created_at,
        updated_at=wf.updated_at,
    )


@router.post("/projects/{project_id}/workflows", response_model=WorkflowOut, status_code=201)
def create_workflow(project_id: Id, body: WorkflowCreate, session: SessionDep) -> WorkflowOut:
    get_project(session, project_id)
    wf = Workflow(
        id=new_id(),
        project_id=project_id,
        name=body.name,
        name_key=name_key(body.name),
        description=body.description,
        draft_json=body.document.model_dump(mode="json") if body.document else EMPTY_DOC,
    )
    session.add(wf)
    try:
        session.commit()
    except IntegrityError as exc:
        raise ApiError(
            409, "workflow_name_conflict", "A workflow with this name already exists."
        ) from exc
    return _workflow_out(session, wf)


@router.get("/projects/{project_id}/workflows", response_model=Page[WorkflowOut])
def list_workflows(project_id: Id, session: SessionDep, page: PageParams) -> Page[WorkflowOut]:
    get_project(session, project_id)
    base = select(Workflow).where(Workflow.project_id == project_id, Workflow.archived_at.is_(None))
    total = session.scalar(select(func.count()).select_from(base.subquery())) or 0
    rows = session.scalars(
        base.order_by(Workflow.updated_at.desc()).limit(page.limit).offset(page.offset)
    ).all()
    return Page[WorkflowOut](
        items=[_workflow_out(session, w) for w in rows],
        total=total,
        limit=page.limit,
        offset=page.offset,
    )


@router.get("/workflows/{workflow_id}", response_model=WorkflowOut)
def read_workflow(workflow_id: Id, session: SessionDep) -> WorkflowOut:
    return _workflow_out(session, _get_workflow(session, workflow_id))


@router.post("/workflows/{workflow_id}/draft", response_model=WorkflowOut)
def save_draft(workflow_id: Id, body: DocumentBody, session: SessionDep) -> WorkflowOut:
    """Autosave the editable draft. Drafts are mutable and never executed directly."""
    wf = _get_workflow(session, workflow_id)
    wf.draft_json = body.document.model_dump(mode="json")
    wf.updated_at = utcnow()
    session.commit()
    return _workflow_out(session, wf)


@router.post("/projects/{project_id}/workflow-validations", response_model=ValidationReport)
def validate_document(project_id: Id, body: DocumentBody, session: SessionDep) -> ValidationReport:
    get_project(session, project_id)
    report, _, _ = validate_for_project(session, project_id, body.document.graph)
    return report


@router.post("/workflows/{workflow_id}/revisions", response_model=RevisionOut, status_code=201)
def create_revision(
    workflow_id: Id, body: DocumentBody, session: SessionDep, response: Response
) -> RevisionOut:
    """Save an immutable, validated revision. Identical graph+layout returns the latest."""
    wf = _get_workflow(session, workflow_id)
    graph = body.document.graph
    report, _, _ = validate_for_project(session, wf.project_id, graph)
    if not report.valid:
        raise ApiError(
            422,
            "invalid_workflow",
            "Only valid workflows can be saved as revisions.",
            {"errors": [e.model_dump() for e in report.errors]},
        )
    digest = graph.digest()
    layout = {k: v.model_dump() for k, v in body.document.layout.items()}
    latest = session.get(WorkflowRevision, wf.latest_revision_id) if wf.latest_revision_id else None
    if latest is not None and latest.graph_digest == digest and latest.layout_json == layout:
        response.status_code = 200
        return _revision_out(latest, created=False)
    number = (
        int(
            session.scalar(
                select(func.max(WorkflowRevision.version_number)).where(
                    WorkflowRevision.workflow_id == wf.id
                )
            )
            or 0
        )
        + 1
    )
    rev = WorkflowRevision(
        id=new_id(),
        workflow_id=wf.id,
        version_number=number,
        graph_json=graph.model_dump(mode="json"),
        graph_digest=digest,
        layout_json=layout,
    )
    session.add(rev)
    session.flush()
    wf.latest_revision_id = rev.id
    wf.draft_json = body.document.model_dump(mode="json")
    wf.updated_at = utcnow()
    session.commit()
    return _revision_out(rev)


@router.get("/workflows/{workflow_id}/revisions", response_model=list[RevisionOut])
def list_revisions(workflow_id: Id, session: SessionDep) -> list[RevisionOut]:
    _get_workflow(session, workflow_id)
    rows = session.scalars(
        select(WorkflowRevision)
        .where(WorkflowRevision.workflow_id == workflow_id)
        .order_by(WorkflowRevision.version_number.desc())
    ).all()
    return [_revision_out(r) for r in rows]


@router.get("/workflow-revisions/{revision_id}", response_model=RevisionOut)
def read_revision(revision_id: Id, session: SessionDep) -> RevisionOut:
    rev, _ = _get_revision(session, revision_id)
    return _revision_out(rev)


@router.post("/workflow-revisions/{revision_id}/validate", response_model=ValidationReport)
def validate_revision(revision_id: Id, session: SessionDep) -> ValidationReport:
    rev, wf = _get_revision(session, revision_id)
    report, _, _ = validate_for_project(
        session, wf.project_id, WorkflowGraph.model_validate(rev.graph_json)
    )
    return report


@router.post("/workflow-revisions/{revision_id}/runs", response_model=JobOut, status_code=202)
def run_revision(revision_id: Id, body: RunRequest, session: SessionDep) -> JobOut:
    """Resolve source versions once (pinning 'latest') and queue the run."""
    rev, wf = _get_revision(session, revision_id)
    job = enqueue_revision_run(session, rev, wf, use_cache=body.use_cache)
    session.commit()
    return JobOut.model_validate(job)


def enqueue_revision_run(
    session: Session, rev: WorkflowRevision, wf: Workflow, *, use_cache: bool = True
) -> Job:
    """Validate a revision against current data and queue its run (caller commits). Shared
    by the API route and the scheduler."""
    report, resolved, manifest = validate_for_project(
        session, wf.project_id, WorkflowGraph.model_validate(rev.graph_json)
    )
    if not report.valid:
        raise ApiError(
            422,
            "invalid_workflow",
            "The revision is not valid against current data.",
            {"errors": [e.model_dump() for e in report.errors]},
        )
    job = jobq.enqueue(
        session,
        project_id=wf.project_id,
        kind="workflow.run",
        payload={
            "revision_id": rev.id,
            "resolved_graph": resolved.model_dump(mode="json"),
            "use_cache": use_cache,
        },
        parameters={"use_cache": use_cache, "graph_digest": rev.graph_digest},
        input_manifest={
            "revision_id": rev.id,
            "sources": manifest,
            "graph_digest": rev.graph_digest,
        },
    )
    run = session.get(Run, job.run_id)
    if run is not None:
        run.revision_id = rev.id
    return job


def _node_run_out(nr: NodeRun) -> NodeRunOut:
    return NodeRunOut(
        id=nr.id,
        run_id=nr.run_id,
        node_id=nr.node_id,
        node_type=nr.node_type,
        node_version=nr.node_version,
        status=nr.status,
        position=nr.position,
        resolved_config=nr.resolved_config,
        cache_key=nr.cache_key,
        cache_hit=nr.cache_hit,
        inputs=nr.inputs,
        outputs=[NodeOutputOut.model_validate(o) for o in nr.outputs],
        rows_in=nr.rows_in,
        rows_out=nr.rows_out,
        diagnostics=nr.diagnostics,
        warnings=nr.warnings,
        duration_ms=nr.duration_ms,
        error_code=nr.error_code,
        error_message=nr.error_message,
        error_details=nr.error_details,
    )


@router.get("/runs/{run_id}/nodes", response_model=list[NodeRunOut])
def run_nodes(run_id: Id, session: SessionDep) -> list[NodeRunOut]:
    run = session.get(Run, run_id)
    if run is None:
        raise not_found("run")
    get_project(session, run.project_id)
    rows = session.scalars(
        select(NodeRun).where(NodeRun.run_id == run_id).order_by(NodeRun.position)
    ).all()
    return [_node_run_out(r) for r in rows]


@router.get("/node-runs/{node_run_id}/outputs/{port}/preview", response_model=PreviewOut)
def node_output_preview(
    node_run_id: Id,
    port: Annotated[str, Path(pattern=r"^[a-z][a-z0-9_]{0,31}$")],
    *,
    session: SessionDep,
    state: StateDep,
    offset: Annotated[int, Query(ge=0)] = 0,
    limit: Annotated[int, Query(ge=1, le=1000)] = 100,
) -> PreviewOut:
    nr = session.get(NodeRun, node_run_id)
    if nr is None:
        raise not_found("node_run")
    run = session.get(Run, nr.run_id)
    if run is None:
        raise not_found("run")
    get_project(session, run.project_id)
    out = next((o for o in nr.outputs if o.get("port") == port), None)
    if out is None or out.get("port_type") != "table" or not out.get("dataset_schema"):
        raise ApiError(404, "output_not_found", "This node has no table output on that port.")
    schema = DatasetSchema.model_validate(out["dataset_schema"])
    path = state.store.resolve(get_artifact(session, str(out["artifact_id"])).locator)
    staging = state.store.new_staging_dir()
    try:
        with ExecutionContext(staging, state.limits).connect() as con:
            rows = con.execute(
                f"SELECT * EXCLUDE (file_row_number) FROM read_parquet({quote_literal(str(path))}, "
                f"file_row_number=true) ORDER BY file_row_number LIMIT {limit} OFFSET {offset}"
            ).fetchall()
    finally:
        state.store.remove_staging_dir(staging)
    return PreviewOut(
        dataset_version_id=nr.id,
        columns=[c.name for c in schema.columns],
        logical_types=[c.logical_type.value for c in schema.columns],
        rows=[[json_scalar(v) for v in r] for r in rows],
        offset=offset,
        limit=limit,
        total_rows=int(out.get("row_count") or 0),
    )


@router.get("/dataset-versions/{version_id}/lineage", response_model=LineageOut)
def lineage(version_id: Id, session: SessionDep) -> LineageOut:
    """Downstream provenance: every artifact derived (transitively) from this version."""
    version, _ = get_version(session, version_id)
    root = version.normalized_artifact_id
    seen = {root}
    frontier = [root]
    links: list[LineageLink] = []
    truncated = False
    while frontier and not truncated:
        edges = session.scalars(
            select(LineageEdge).where(LineageEdge.input_artifact_id.in_(frontier))
        ).all()
        frontier = []
        for e in edges:
            nr = session.get(NodeRun, e.node_run_id)
            links.append(
                LineageLink(
                    input_artifact_id=e.input_artifact_id,
                    output_artifact_id=e.output_artifact_id,
                    node_run_id=e.node_run_id,
                    run_id=e.run_id,
                    node_id=nr.node_id if nr else "",
                    node_type=nr.node_type if nr else "",
                    relation=e.relation,
                )
            )
            if e.output_artifact_id not in seen:
                seen.add(e.output_artifact_id)
                frontier.append(e.output_artifact_id)
            if len(links) >= MAX_LINEAGE_LINKS:
                truncated = True
                break
    nodes = []
    for art_id in seen:
        art = session.get(Artifact, art_id)
        if art is None:
            continue
        label = f"dataset v{version.version_number}" if art_id == root else art.kind
        nodes.append(LineageNode(artifact_id=art.id, kind=art.kind, digest=art.digest, label=label))
    return LineageOut(root_artifact_id=root, nodes=nodes, links=links, truncated=truncated)


@router.get("/workflow-revisions/{revision_id}/manifest", response_model=PortableManifest)
def revision_manifest(revision_id: Id, session: SessionDep) -> PortableManifest:
    """Portable manifest: resolved graph, pinned input digests/schemas, environment. No data."""
    rev, wf = _get_revision(session, revision_id)
    report, resolved, manifest = validate_for_project(
        session, wf.project_id, WorkflowGraph.model_validate(rev.graph_json)
    )
    if not report.valid:
        raise ApiError(
            422,
            "invalid_workflow",
            "The revision is not valid against current data.",
            {"errors": [e.model_dump() for e in report.errors]},
        )
    inputs = []
    for node_id, entry in sorted(manifest.items()):
        version, _ = get_version(session, entry["dataset_version_id"])
        inputs.append(
            ManifestInput(
                node_id=node_id,
                dataset_version_id=version.id,
                digest=version.digest,
                row_count=version.row_count,
                dataset_schema=DatasetSchema.model_validate(version.schema_json),
            )
        )
    env = environment_fingerprint()
    return PortableManifest(
        workflow_name=wf.name,
        revision_id=rev.id,
        version_number=rev.version_number,
        graph_digest=rev.graph_digest,
        resolved_graph=resolved,
        inputs=inputs,
        environment=env,
        environment_hash=environment_hash(env),
        exported_at=utcnow(),
    )


@router.get("/workflow-revisions/{revision_id}/sql", response_model=SqlExportOut)
def revision_sql(
    revision_id: Id,
    session: SessionDep,
    target: Annotated[str, Query(pattern=r"^[A-Za-z][A-Za-z0-9_-]{0,63}$")],
) -> SqlExportOut:
    """DuckDB SQL for one node's table output (relational subset only; blockers reported)."""
    rev, wf = _get_revision(session, revision_id)
    _, resolved, _ = validate_for_project(
        session, wf.project_id, WorkflowGraph.model_validate(rev.graph_json)
    )
    export = emit_sql(resolved, builtin_registry(), schema_lookup(session, wf.project_id), target)
    return SqlExportOut(
        target=export.target,
        supported=export.supported,
        sql=export.sql,
        blockers=export.blockers,
        limitations=export.limitations,
        inputs=export.inputs,
    )
