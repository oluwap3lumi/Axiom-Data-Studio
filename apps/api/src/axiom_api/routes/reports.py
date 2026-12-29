"""Reports (P7.2): definitions, immutable renders, exports and claim verification; and the
sources a report can cite."""

from __future__ import annotations

import datetime as dt
from typing import Annotated, Any

from fastapi import APIRouter, Depends, Path, Query
from fastapi.responses import Response
from pydantic import BaseModel, ConfigDict
from sqlalchemy import select
from sqlalchemy.orm import Session

from axiom_api import signing
from axiom_api.errors import not_found
from axiom_api.persistence.db import new_id, utcnow
from axiom_api.persistence.models import (
    AnalysisResult,
    DecisionRun,
    ModelVersion,
    NodeRun,
    Report,
    ReportRender,
    Run,
    WorkflowRevision,
)
from axiom_api.routes.deps import UUID_PATTERN
from axiom_api.routes.signatures import SignatureCheck, check_artifact
from axiom_api.services.catalog import get_artifact, get_project, read_json_artifact
from axiom_api.services.report_store import render_and_store
from axiom_api.services.reports import ReportDefinition, verify
from axiom_api.state import AppState, get_session, get_state

router = APIRouter(tags=["reports"])
SessionDep = Annotated[Session, Depends(get_session)]
StateDep = Annotated[AppState, Depends(get_state)]
Id = Annotated[str, Path(pattern=UUID_PATTERN)]


class ReportBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    definition: ReportDefinition


class RenderOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: str
    report_id: str
    run_id: str | None
    content_sha256: str
    claims: int
    evidence: int
    created_at: dt.datetime


class ReportOut(BaseModel):
    id: str
    project_id: str
    title: str
    definition: ReportDefinition
    created_at: dt.datetime
    updated_at: dt.datetime
    renders: list[RenderOut]


class VerifyOut(BaseModel):
    """``verified`` is about the claims and evidence; ``signatures`` says, per stored file
    (json, html, csv), whether the deployment's signature still matches its bytes."""

    verified: bool
    claims_checked: int
    evidence_checked: int
    failures: list[str]
    signatures: list[SignatureCheck] = []


class SourceItem(BaseModel):
    kind: str
    id: str
    label: str
    detail: str
    tables: list[str] = []
    columns: list[str] = []
    created_at: dt.datetime


def _report(session: Session, report_id: str) -> Report:
    r = session.get(Report, report_id)
    if r is None:
        raise not_found("report")
    return r


def _out(session: Session, r: Report) -> ReportOut:
    renders = session.scalars(
        select(ReportRender)
        .where(ReportRender.report_id == r.id)
        .order_by(ReportRender.created_at.desc())
        .limit(50)
    ).all()
    return ReportOut(
        id=r.id,
        project_id=r.project_id,
        title=r.title,
        definition=ReportDefinition.model_validate(r.definition),
        created_at=r.created_at,
        updated_at=r.updated_at,
        renders=[RenderOut.model_validate(x) for x in renders],
    )


@router.post("/projects/{project_id}/reports", response_model=ReportOut, status_code=201)
def create_report(project_id: Id, body: ReportBody, session: SessionDep) -> ReportOut:
    get_project(session, project_id)
    r = Report(
        id=new_id(),
        project_id=project_id,
        title=body.definition.title,
        definition=body.definition.model_dump(mode="json"),
    )
    session.add(r)
    session.commit()
    return _out(session, r)


@router.get("/projects/{project_id}/reports", response_model=list[ReportOut])
def list_reports(project_id: Id, session: SessionDep) -> list[ReportOut]:
    get_project(session, project_id)
    return [
        _out(session, r)
        for r in session.scalars(
            select(Report).where(Report.project_id == project_id).order_by(Report.updated_at.desc())
        ).all()
    ]


@router.get("/reports/{report_id}", response_model=ReportOut)
def read_report(report_id: Id, session: SessionDep) -> ReportOut:
    return _out(session, _report(session, report_id))


@router.post("/reports/{report_id}/definition", response_model=ReportOut)
def update_report(report_id: Id, body: ReportBody, session: SessionDep) -> ReportOut:
    """Edit the definition. Earlier renders keep the definition they were made from."""
    r = _report(session, report_id)
    r.definition, r.title, r.updated_at = (
        body.definition.model_dump(mode="json"),
        body.definition.title,
        utcnow(),
    )
    session.commit()
    return _out(session, r)


@router.post("/reports/{report_id}/renders", response_model=RenderOut, status_code=201)
def create_render(report_id: Id, session: SessionDep, state: StateDep) -> RenderOut:
    rec = render_and_store(session, state.store, _report(session, report_id))
    arts = [
        get_artifact(session, a)
        for a in (rec.json_artifact_id, rec.html_artifact_id, rec.csv_artifact_id)
    ]
    signing.sign_artifacts(session, signing.load_signer(state.settings), arts)
    session.commit()
    return RenderOut.model_validate(rec)


def _render(session: Session, render_id: str) -> ReportRender:
    rec = session.get(ReportRender, render_id)
    if rec is None:
        raise not_found("report render")
    return rec


@router.get(
    "/report-renders/{render_id}/export",
    response_class=Response,
    responses={200: {"content": {"text/html": {}, "application/json": {}, "text/csv": {}}}},
)
def export_render(
    render_id: Id,
    session: SessionDep,
    state: StateDep,
    format: Annotated[str, Query(pattern="^(html|json|csv)$")] = "html",
) -> Response:
    rec = _render(session, render_id)
    art_id = {
        "html": rec.html_artifact_id,
        "json": rec.json_artifact_id,
        "csv": rec.csv_artifact_id,
    }[format]
    art = get_artifact(session, art_id)
    body = state.store.resolve(art.locator).read_bytes()
    name = f"axiom-report-{rec.id[:8]}.{'csv' if format == 'csv' else format}"
    return Response(
        content=body,
        media_type=art.media_type,
        headers={
            "Content-Disposition": f'attachment; filename="{name}"',
            "X-Content-Type-Options": "nosniff",
            "Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'; sandbox",
        },
    )


@router.get("/report-renders/{render_id}/verify", response_model=VerifyOut)
def verify_render(render_id: Id, session: SessionDep, state: StateDep) -> VerifyOut:
    """Re-open every cited artifact, re-check its sha256, and check every claimed value."""
    rec = _render(session, render_id)
    doc = read_json_artifact(state.store, get_artifact(session, rec.json_artifact_id))
    checks = [
        check_artifact(session, state, a)
        for a in (rec.json_artifact_id, rec.html_artifact_id, rec.csv_artifact_id)
    ]
    return VerifyOut(**verify(session, state.store, doc), signatures=checks)


@router.get("/projects/{project_id}/report-sources", response_model=list[SourceItem])
def report_sources(
    project_id: Id,
    session: SessionDep,
    state: StateDep,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
) -> list[SourceItem]:
    """Stored results a report can cite (most recent first)."""
    get_project(session, project_id)
    out: list[SourceItem] = []
    for a in session.scalars(
        select(AnalysisResult)
        .where(AnalysisResult.project_id == project_id)
        .order_by(AnalysisResult.created_at.desc())
        .limit(limit)
    ).all():
        env: dict[str, Any] = read_json_artifact(state.store, get_artifact(session, a.artifact_id))
        tables = env["result"].get("tables", [])
        out.append(
            SourceItem(
                kind="analysis_result",
                id=a.id,
                label=a.title,
                detail=f"{a.method_id} · {a.status}",
                tables=[t["name"] for t in tables],
                columns=sorted({c for t in tables for c in t["columns"]}),
                created_at=a.created_at,
            )
        )
    for m in session.scalars(
        select(ModelVersion)
        .where(ModelVersion.project_id == project_id)
        .order_by(ModelVersion.created_at.desc())
        .limit(limit)
    ).all():
        out.append(
            SourceItem(
                kind="model_version",
                id=m.id,
                label=m.name,
                detail=f"{m.task} · {m.algorithm}",
                created_at=m.created_at,
            )
        )
    for d in session.scalars(
        select(DecisionRun)
        .where(DecisionRun.project_id == project_id)
        .order_by(DecisionRun.created_at.desc())
        .limit(limit)
    ).all():
        out.append(
            SourceItem(
                kind="decision_run",
                id=d.id,
                label=d.label,
                detail=f"{d.kind} · {d.status}",
                created_at=d.created_at,
            )
        )
    nodes = session.execute(
        select(NodeRun, WorkflowRevision)
        .join(Run, Run.id == NodeRun.run_id)
        .join(WorkflowRevision, WorkflowRevision.id == Run.revision_id)
        .where(
            Run.project_id == project_id,
            NodeRun.status == "succeeded",
            NodeRun.node_type != "dataset.source",
        )
        .order_by(NodeRun.created_at.desc())
        .limit(limit)
    ).all()
    for nr, rev in nodes:
        table = next((o for o in nr.outputs if o.get("port_type") == "table"), None)
        if table is None:
            continue
        cols = [c["name"] for c in (table.get("dataset_schema") or {}).get("columns", [])]
        out.append(
            SourceItem(
                kind="workflow_output",
                id=nr.id,
                label=f"{nr.node_id} (revision {rev.version_number})",
                detail=f"{nr.node_type} · {table.get('row_count', '?')} rows",
                tables=[nr.node_id],
                columns=cols,
                created_at=nr.created_at,
            )
        )
    return sorted(out, key=lambda s: s.created_at, reverse=True)
