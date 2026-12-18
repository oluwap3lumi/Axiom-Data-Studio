"""Decision Lab (P6): optimisation models with immutable revisions, solver runs, sweeps,
scenario comparisons and Monte Carlo — all executed by the runner on a pinned revision —
plus decision briefs with an explicit approval step.

Nothing here acts on the outside world: an approved brief is a record, not an instruction.
"""

from __future__ import annotations

import csv
import datetime as dt
import hashlib
import io
import json
from typing import Annotated, Any, Literal, cast

from fastapi import APIRouter, Depends, Path, Query
from fastapi.responses import Response
from pydantic import BaseModel, ConfigDict, Field, JsonValue, TypeAdapter, model_validator
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from axiom_api import jobs as jobq
from axiom_api.errors import ApiError, not_found
from axiom_api.persistence.db import new_id, utcnow
from axiom_api.persistence.models import (
    AnalysisResult,
    Dataset,
    DatasetVersion,
    DecisionBrief,
    DecisionModel,
    DecisionModelRevision,
    DecisionRun,
    ModelVersion,
)
from axiom_api.routes.deps import UUID_PATTERN
from axiom_api.schemas import JobOut
from axiom_api.services.catalog import get_artifact, get_project, name_key, read_json_artifact
from axiom_api.state import AppState, get_session, get_state
from axiom_engine.contracts.optimization import (
    DecisionRunConfig,
    DecisionRunEnvelope,
    EvidenceRef,
    OptimizationModel,
)
from axiom_engine.errors import EngineError
from axiom_engine.optimization.runs import model_sha256
from axiom_engine.optimization.solver import apply_changes
from axiom_engine.optimization.templates import TemplateInput, build
from axiom_engine.reporting.exports import safe_cell

router = APIRouter(tags=["decisions"])
SessionDep = Annotated[Session, Depends(get_session)]
StateDep = Annotated[AppState, Depends(get_state)]
Id = Annotated[str, Path(pattern=UUID_PATTERN)]


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class ModelCreate(_Strict):
    name: str = Field(min_length=1, max_length=120)
    spec: OptimizationModel | None = None
    template: dict[str, Any] | None = Field(
        None, description="Template input (resource_allocation / transportation / scheduling)"
    )
    note: str = Field("", max_length=1000)

    @model_validator(mode="after")
    def _one(self) -> ModelCreate:
        if (self.spec is None) == (self.template is None):
            raise ValueError("give either spec or template")
        return self


class ModelRevise(_Strict):
    base_revision: int = Field(ge=1)
    spec: OptimizationModel
    note: str = Field("", max_length=1000)


class RevisionInfo(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    number: int
    sha256: str
    note: str
    source: dict[str, Any]
    created_at: dt.datetime


class DecisionModelOut(BaseModel):
    id: str
    project_id: str
    name: str
    current_revision: int
    spec: OptimizationModel
    revisions: list[RevisionInfo]
    created_at: dt.datetime


class DecisionModelSummary(BaseModel):
    id: str
    name: str
    current_revision: int
    variables: int
    constraints: int
    created_at: dt.datetime


class RunCreate(_Strict):
    config: DecisionRunConfig
    revision: int | None = Field(None, ge=1, description="Default: the current revision")
    label: str = Field("", max_length=120)


class DecisionRunSummary(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: str
    model_id: str
    revision: int
    kind: str
    label: str
    status: str
    summary: dict[str, Any]
    run_id: str
    created_at: dt.datetime


class DecisionRunOut(DecisionRunSummary):
    envelope: DecisionRunEnvelope


# --- helpers ----------------------------------------------------------------------------
def _check_evidence(session: Session, project_id: str, refs: list[EvidenceRef]) -> None:
    for ref in refs:
        if ref.kind == "note":
            if not ref.note.strip():
                raise EngineError("invalid_evidence", "A note reference needs text.")
            continue
        found: Any = None
        if ref.ref_id:
            if ref.kind == "dataset_version":
                v = session.get(DatasetVersion, ref.ref_id)
                found = session.get(Dataset, v.dataset_id) if v else None
            else:
                table = {
                    "analysis_result": AnalysisResult,
                    "model_version": ModelVersion,
                    "decision_run": DecisionRun,
                }[ref.kind]
                found = session.get(table, ref.ref_id)
        if found is None or found.project_id != project_id:
            raise EngineError(
                "invalid_evidence",
                f"Evidence {ref.kind} '{(ref.ref_id or '')[:40]}' does not exist in this project.",
            )


def _validate_spec(session: Session, project_id: str, spec: OptimizationModel) -> None:
    refs = [*spec.objective.evidence, *(e for c in spec.constraints for e in c.evidence)]
    _check_evidence(session, project_id, refs)


def _model(session: Session, model_id: str) -> DecisionModel:
    dm = session.get(DecisionModel, model_id)
    if dm is None:
        raise not_found("decision model")
    return dm


def _revision(
    session: Session, dm: DecisionModel, number: int | None = None
) -> DecisionModelRevision:
    rev = session.scalars(
        select(DecisionModelRevision).where(
            DecisionModelRevision.model_id == dm.id,
            DecisionModelRevision.number == (number or dm.current_revision),
        )
    ).first()
    if rev is None:
        raise not_found("model revision")
    return rev


def _model_out(session: Session, dm: DecisionModel) -> DecisionModelOut:
    revs = session.scalars(
        select(DecisionModelRevision)
        .where(DecisionModelRevision.model_id == dm.id)
        .order_by(DecisionModelRevision.number)
    ).all()
    cur = next(r for r in revs if r.number == dm.current_revision)
    return DecisionModelOut(
        id=dm.id,
        project_id=dm.project_id,
        name=dm.name,
        current_revision=dm.current_revision,
        spec=OptimizationModel.model_validate(cur.spec),
        revisions=[RevisionInfo.model_validate(r) for r in revs],
        created_at=dm.created_at,
    )


def _add_revision(
    session: Session,
    dm: DecisionModel,
    spec: OptimizationModel,
    *,
    number: int,
    note: str,
    source: dict[str, Any],
) -> None:
    session.add(
        DecisionModelRevision(
            id=new_id(),
            model_id=dm.id,
            number=number,
            spec=spec.model_dump(mode="json"),
            sha256=model_sha256(spec),
            source=source,
            note=note,
        )
    )


def _run_summary(session: Session, r: DecisionRun) -> DecisionRunSummary:
    rev = session.get(DecisionModelRevision, r.revision_id)
    return DecisionRunSummary(
        id=r.id,
        model_id=r.model_id,
        revision=rev.number if rev else 0,
        kind=r.kind,
        label=r.label,
        status=r.status,
        summary=r.summary,
        run_id=r.run_id,
        created_at=r.created_at,
    )


def _envelope(session: Session, state: AppState, r: DecisionRun) -> DecisionRunEnvelope:
    return DecisionRunEnvelope.model_validate(
        read_json_artifact(state.store, get_artifact(session, r.artifact_id))
    )


# --- templates and models -------------------------------------------------------------------
@router.get("/decision-templates/schema")
def template_schema() -> dict[str, Any]:
    return TypeAdapter(TemplateInput).json_schema()


@router.post("/decision-templates/preview", response_model=OptimizationModel)
def preview_template(body: dict[str, Any]) -> OptimizationModel:
    """Writes the explicit model a template would create (no data, nothing stored)."""
    return build(body)


@router.post(
    "/projects/{project_id}/decision-models", response_model=DecisionModelOut, status_code=201
)
def create_model(project_id: Id, body: ModelCreate, session: SessionDep) -> DecisionModelOut:
    get_project(session, project_id)
    spec = body.spec if body.spec is not None else build(body.template or {})
    spec = spec.model_copy(update={"name": body.name})
    _validate_spec(session, project_id, spec)
    dm = DecisionModel(
        id=new_id(),
        project_id=project_id,
        name=body.name,
        name_key=name_key(body.name),
        current_revision=1,
    )
    session.add(dm)
    try:
        session.flush()
    except IntegrityError as exc:
        raise ApiError(
            409, "decision_model_name_conflict", "A decision model with this name already exists."
        ) from exc
    _add_revision(
        session,
        dm,
        spec,
        number=1,
        note=body.note or "created",
        source={"template": body.template} if body.template else {"kind": "manual"},
    )
    session.commit()
    return _model_out(session, dm)


@router.get("/projects/{project_id}/decision-models", response_model=list[DecisionModelSummary])
def list_models(project_id: Id, session: SessionDep) -> list[DecisionModelSummary]:
    get_project(session, project_id)
    out = []
    for dm in session.scalars(
        select(DecisionModel)
        .where(DecisionModel.project_id == project_id)
        .order_by(DecisionModel.created_at.desc())
    ).all():
        spec = _revision(session, dm).spec
        out.append(
            DecisionModelSummary(
                id=dm.id,
                name=dm.name,
                current_revision=dm.current_revision,
                variables=len(spec["variables"]),
                constraints=len(spec["constraints"]),
                created_at=dm.created_at,
            )
        )
    return out


@router.get("/decision-models/{model_id}", response_model=DecisionModelOut)
def read_model(model_id: Id, session: SessionDep) -> DecisionModelOut:
    return _model_out(session, _model(session, model_id))


@router.get("/decision-models/{model_id}/revisions/{number}", response_model=OptimizationModel)
def read_revision(
    model_id: Id, number: Annotated[int, Path(ge=1)], session: SessionDep
) -> OptimizationModel:
    return OptimizationModel.model_validate(
        _revision(session, _model(session, model_id), number).spec
    )


@router.post(
    "/decision-models/{model_id}/revisions", response_model=DecisionModelOut, status_code=201
)
def revise_model(model_id: Id, body: ModelRevise, session: SessionDep) -> DecisionModelOut:
    dm = _model(session, model_id)
    if body.base_revision != dm.current_revision:
        raise ApiError(
            409,
            "model_revision_conflict",
            f"The model changed since revision {body.base_revision} (now {dm.current_revision}); reload and reapply.",
        )
    spec = body.spec.model_copy(update={"name": dm.name})
    if model_sha256(spec) == _revision(session, dm).sha256:
        raise ApiError(422, "model_unchanged", "No changes to save.")
    _validate_spec(session, dm.project_id, spec)
    dm.current_revision += 1
    _add_revision(
        session,
        dm,
        spec,
        number=dm.current_revision,
        note=body.note,
        source={"kind": "edit", "base_revision": body.base_revision},
    )
    session.commit()
    return _model_out(session, dm)


# --- runs ----------------------------------------------------------------------------------
@router.post("/decision-models/{model_id}/runs", response_model=JobOut, status_code=202)
def start_run(model_id: Id, body: RunCreate, session: SessionDep) -> JobOut:
    dm = _model(session, model_id)
    rev = _revision(session, dm, body.revision)
    spec = OptimizationModel.model_validate(rev.spec)
    cfg = body.config
    # Validate every referenced name before queueing (422 instead of a failed job).
    if cfg.sweep is not None:
        apply_changes(spec, [cfg.sweep.axis.model_copy(update={"value": cfg.sweep.values[0]})])
    for sc in cfg.scenarios or []:
        apply_changes(spec, sc.changes)
    if cfg.monte_carlo is not None:
        for inp in cfg.monte_carlo.inputs:
            apply_changes(spec, [inp.target.model_copy(update={"value": 1.0})])
            _check_evidence(session, dm.project_id, inp.evidence)
    resolved = cfg.model_dump(mode="json")
    job = jobq.enqueue(
        session,
        project_id=dm.project_id,
        kind="decision.run",
        payload={"revision_id": rev.id, "config": resolved, "label": body.label or cfg.kind},
        parameters=resolved,
        input_manifest={
            "decision_model_id": dm.id,
            "revision": rev.number,
            "model_sha256": rev.sha256,
        },
    )
    session.commit()
    return JobOut.model_validate(job)


@router.get("/decision-models/{model_id}/runs", response_model=list[DecisionRunSummary])
def list_runs(
    model_id: Id, session: SessionDep, limit: Annotated[int, Query(ge=1, le=200)] = 50
) -> list[DecisionRunSummary]:
    _model(session, model_id)
    rows = session.scalars(
        select(DecisionRun)
        .where(DecisionRun.model_id == model_id)
        .order_by(DecisionRun.created_at.desc())
        .limit(limit)
    ).all()
    return [_run_summary(session, r) for r in rows]


@router.get("/decision-runs/{run_id}", response_model=DecisionRunOut)
def read_run(run_id: Id, session: SessionDep, state: StateDep) -> DecisionRunOut:
    r = session.get(DecisionRun, run_id)
    if r is None:
        raise not_found("decision run")
    return DecisionRunOut(
        **_run_summary(session, r).model_dump(), envelope=_envelope(session, state, r)
    )


def _csv(header: list[str], rows: list[list[Any]]) -> str:
    buf = io.StringIO()
    w = csv.writer(buf, lineterminator="\n")
    w.writerow(header)
    for row in rows:
        w.writerow([safe_cell(v) for v in row])
    return buf.getvalue()


@router.get(
    "/decision-runs/{run_id}/export",
    response_class=Response,
    responses={200: {"content": {"text/csv": {}, "application/json": {}}}},
)
def export_run(
    run_id: Id,
    session: SessionDep,
    state: StateDep,
    format: Annotated[str, Query(pattern="^(json|csv)$")] = "json",
) -> Response:
    """Exports derived from the stored result only (never re-solved)."""
    r = session.get(DecisionRun, run_id)
    if r is None:
        raise not_found("decision run")
    env = _envelope(session, state, r)
    stem = f"axiom-decision-{env.kind}-{r.id[:8]}"
    header: list[str]
    rows: list[list[Any]]
    if format == "json":
        body, media, name = env.model_dump_json(indent=2), "application/json", f"{stem}.json"
    else:
        if env.solve is not None:
            s = env.solve
            rows = [
                ["variable", v.name, v.description, v.value, v.unit, v.reduced_cost]
                for v in s.variables
            ] + [["constraint", c.name, c.op, c.lhs, c.rhs, c.shadow_price] for c in s.constraints]
            header = [
                "kind",
                "name",
                "description_or_op",
                "value_or_lhs",
                "unit_or_rhs",
                "reduced_cost_or_shadow_price",
            ]
            rows.insert(0, ["status", s.status, s.message, s.objective_value, s.gap, None])
        elif env.sweep is not None:
            header, rows = (
                ["value", "status", "objective", "gap"],
                [
                    [p["value"], p["status"], p["objective"], p["gap"]]
                    for p in cast(list[dict[str, Any]], env.sweep)
                ],
            )
        elif env.scenarios is not None:
            header, rows = (
                ["scenario", "status", "objective", "changes"],
                [
                    [
                        x["name"],
                        x["result"]["status"],
                        x["result"]["objective_value"],
                        json.dumps(x["changes"]),
                    ]
                    for x in cast(list[dict[str, Any]], env.scenarios)
                ],
            )
        else:
            mc = env.monte_carlo
            assert mc is not None  # noqa: S101 - envelope kinds are exhaustive
            header = ["statistic", "value"]
            rows = [[k, v] for k, v in mc.objective.model_dump().items()] + [
                [f"P(violate {c['constraint']})", c["probability"]] for c in mc.constraint_violation
            ]
        body, media, name = _csv(header, rows), "text/csv", f"{stem}.csv"
    return Response(
        content=body,
        media_type=media,
        headers={
            "Content-Disposition": f'attachment; filename="{name}"',
            "X-Content-Type-Options": "nosniff",
        },
    )


# --- decision briefs ------------------------------------------------------------------
class BriefCreate(_Strict):
    title: str = Field(min_length=1, max_length=200)
    problem: str = Field(min_length=1, max_length=5000)
    recommended_run_id: str = Field(
        pattern=r"^[0-9a-f-]{36}$", description="A solve run with a feasible recommendation"
    )
    alternative_run_ids: list[str] = Field(default_factory=list, max_length=10)
    uncertainty_run_id: str | None = Field(None, pattern=r"^[0-9a-f-]{36}$")
    assumptions: list[str] = Field(default_factory=list, max_length=30)
    risks: list[str] = Field(default_factory=list, max_length=30)
    evidence: list[EvidenceRef] = Field(default_factory=list, max_length=30)
    supersedes_id: str | None = Field(None, pattern=r"^[0-9a-f-]{36}$")


class BriefDecision(_Strict):
    decision: Literal["approved", "rejected"]
    decided_by: str = Field(min_length=1, max_length=80)
    note: str = Field("", max_length=2000)


class BriefOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: str
    project_id: str
    model_id: str
    title: str
    status: str
    content: dict[str, JsonValue]
    content_sha256: str
    decided_by: str | None
    decided_at: dt.datetime | None
    decision_note: str | None
    supersedes_id: str | None
    created_at: dt.datetime


def _run_for(session: Session, run_id: str, project_id: str, model_id: str) -> DecisionRun:
    r = session.get(DecisionRun, run_id)
    if r is None or r.project_id != project_id or r.model_id != model_id:
        raise EngineError(
            "invalid_run", f"Run '{run_id[:12]}' is not a run of this decision model."
        )
    return r


def _option(session: Session, state: AppState, r: DecisionRun) -> dict[str, Any]:
    env = _envelope(session, state, r)
    s = env.solve
    if s is None:
        raise EngineError("invalid_run", "Options must be solve runs.")
    return {
        "run_id": r.id,
        "label": r.label,
        "model_revision": env.model.revision,
        "model_sha256": env.model.sha256,
        "status": s.status,
        "recommendation_allowed": s.recommendation_allowed,
        "objective": s.objective_value,
        "gap": s.gap,
        "decision": [
            {"name": v.name, "description": v.description, "value": v.value, "unit": v.unit}
            for v in s.variables
            if abs(v.value) > 1e-12
        ],
        "binding_constraints": [c.name for c in s.constraints if c.binding],
        "solver": s.solver,
        "environment_hash": env.environment_hash,
    }


@router.post("/decision-models/{model_id}/briefs", response_model=BriefOut, status_code=201)
def create_brief(model_id: Id, body: BriefCreate, session: SessionDep, state: StateDep) -> BriefOut:
    """Freezes the brief's content (with run provenance) and starts it as a draft. Only a
    run with a feasible, independently checked solution can be the recommendation."""
    dm = _model(session, model_id)
    rec = _run_for(session, body.recommended_run_id, dm.project_id, dm.id)
    recommended = _option(session, state, rec)
    if not recommended["recommendation_allowed"]:
        raise EngineError(
            "not_recommendable",
            f"The chosen run has status '{recommended['status']}'; only an optimal or feasible (checked) solution can be recommended.",
        )
    alternatives = [
        _option(session, state, _run_for(session, rid, dm.project_id, dm.id))
        for rid in body.alternative_run_ids
        if rid != body.recommended_run_id
    ]
    uncertainty = None
    if body.uncertainty_run_id:
        ur = _run_for(session, body.uncertainty_run_id, dm.project_id, dm.id)
        env = _envelope(session, state, ur)
        if env.monte_carlo is None:
            raise EngineError("invalid_run", "The uncertainty run must be a Monte Carlo run.")
        mc = env.monte_carlo
        uncertainty = {
            "run_id": ur.id,
            "mode": mc.mode,
            "samples": mc.samples,
            "seed": mc.seed,
            "objective": mc.objective.model_dump(mode="json"),
            "constraint_violation": mc.constraint_violation,
            "inputs": [i.model_dump(mode="json") for i in env.config.monte_carlo.inputs]
            if env.config.monte_carlo
            else [],
        }
    _check_evidence(session, dm.project_id, body.evidence)
    if body.supersedes_id:
        prev = session.get(DecisionBrief, body.supersedes_id)
        if prev is None or prev.model_id != dm.id:
            raise EngineError(
                "invalid_brief", "The superseded brief does not belong to this model."
            )
    rec_rev = session.get(DecisionModelRevision, rec.revision_id)
    if rec_rev is None:  # pragma: no cover - foreign key
        raise not_found("model revision")
    spec = OptimizationModel.model_validate(rec_rev.spec)
    content: dict[str, Any] = {
        "problem": body.problem,
        "model": {
            "name": dm.name,
            "revision": recommended["model_revision"],
            "sha256": recommended["model_sha256"],
        },
        "objective": {
            "sense": spec.objective.sense,
            "unit": spec.objective.unit,
            "description": spec.objective.description,
        },
        "constraints": [
            {"name": c.name, "op": c.op, "rhs": c.rhs, "unit": c.unit, "description": c.description}
            for c in spec.constraints
        ],
        "assumptions": [*spec.assumptions, *body.assumptions],
        "recommended": recommended,
        "alternatives": alternatives,
        "uncertainty": uncertainty,
        "risks": body.risks,
        "evidence": [e.model_dump(mode="json") for e in body.evidence],
        "statement": "This brief records an analysis for a human decision. Approving it does not execute anything; results are conditional on the stated model, assumptions and data.",
    }
    digest = (
        "sha256:"
        + hashlib.sha256(
            json.dumps(content, sort_keys=True, ensure_ascii=False).encode("utf-8")
        ).hexdigest()
    )
    b = DecisionBrief(
        id=new_id(),
        project_id=dm.project_id,
        model_id=dm.id,
        title=body.title,
        status="draft",
        content=content,
        content_sha256=digest,
        supersedes_id=body.supersedes_id,
    )
    session.add(b)
    session.commit()
    return BriefOut.model_validate(b)


@router.get("/decision-models/{model_id}/briefs", response_model=list[BriefOut])
def list_briefs(model_id: Id, session: SessionDep) -> list[BriefOut]:
    _model(session, model_id)
    return [
        BriefOut.model_validate(b)
        for b in session.scalars(
            select(DecisionBrief)
            .where(DecisionBrief.model_id == model_id)
            .order_by(DecisionBrief.created_at.desc())
        ).all()
    ]


@router.post("/decision-briefs/{brief_id}/decision", response_model=BriefOut)
def decide(brief_id: Id, body: BriefDecision, session: SessionDep) -> BriefOut:
    """One-way: draft → approved | rejected, by a named person. Decided briefs are final;
    approving one marks the brief it supersedes as superseded."""
    b = session.get(DecisionBrief, brief_id)
    if b is None:
        raise not_found("decision brief")
    if b.status != "draft":
        raise ApiError(
            409,
            "brief_already_decided",
            f"This brief is already {b.status}; create a new brief that supersedes it.",
        )
    b.status, b.decided_by, b.decided_at, b.decision_note = (
        body.decision,
        body.decided_by,
        utcnow(),
        body.note,
    )
    if body.decision == "approved" and b.supersedes_id:
        prev = session.get(DecisionBrief, b.supersedes_id)
        if prev is not None and prev.status == "approved":
            prev.status = "superseded"
    session.commit()
    return BriefOut.model_validate(b)


@router.get(
    "/decision-briefs/{brief_id}/export",
    response_class=Response,
    responses={200: {"content": {"text/html": {}, "application/json": {}}}},
)
def export_brief(
    brief_id: Id,
    session: SessionDep,
    format: Annotated[str, Query(pattern="^(html|json)$")] = "html",
) -> Response:
    from axiom_engine.optimization.report import brief_html  # noqa: PLC0415

    b = session.get(DecisionBrief, brief_id)
    if b is None:
        raise not_found("decision brief")
    out = BriefOut.model_validate(b)
    if format == "json":
        body, media, ext = out.model_dump_json(indent=2), "application/json", "json"
    else:
        body, media, ext = brief_html(out.model_dump(mode="json")), "text/html", "html"
    return Response(
        content=body,
        media_type=media,
        headers={
            "Content-Disposition": f'attachment; filename="axiom-decision-brief-{b.id[:8]}.{ext}"',
            "X-Content-Type-Options": "nosniff",
            "Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'; sandbox",
        },
    )
