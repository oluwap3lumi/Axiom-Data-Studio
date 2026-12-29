"""Workflow export bundles and portable-workflow import (P7.1).

* ``POST /workflow-revisions/{id}/exports`` returns a zip (manifest, run.py, notebook, SQL,
  capability map, pinned requirements, README). Data is excluded unless ``include_data``.
* ``POST /projects/{id}/workflow-imports`` recreates a portable workflow in this workspace:
  every manifest input is mapped to a dataset version here, whose sha256 must equal the
  pinned digest (approved fixtures). A digest mismatch is only accepted with an explicit
  flag *and* an identical schema, and it is recorded in the workflow description.
"""

from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Depends, Path, Response
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from axiom_api import signing
from axiom_api.errors import ApiError, not_found
from axiom_api.persistence.db import new_id
from axiom_api.persistence.models import Workflow
from axiom_api.routes.deps import UUID_PATTERN
from axiom_api.routes.workflows import (
    _get_revision,
    _workflow_out,
    create_revision,
    revision_manifest,
)
from axiom_api.schemas import DocumentBody, WorkflowOut
from axiom_api.services.catalog import get_artifact, get_project, get_version, name_key
from axiom_api.state import AppState, get_session, get_state
from axiom_engine.compiler.bundle import build_bundle
from axiom_engine.compiler.manifest import PortableManifest
from axiom_engine.contracts.schema import DatasetSchema
from axiom_engine.contracts.workflow import NodeSpec, WorkflowDocument, WorkflowGraph
from axiom_engine.errors import EngineError

router = APIRouter(tags=["exports"])
SessionDep = Annotated[Session, Depends(get_session)]
StateDep = Annotated[AppState, Depends(get_state)]
Id = Annotated[str, Path(pattern=UUID_PATTERN)]


class ExportRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    include_data: bool = Field(
        False, description="Copy the input snapshots into the bundle (explicit opt-in)"
    )


class WorkflowImportRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    manifest: PortableManifest
    name: str = Field(min_length=1, max_length=120)
    inputs: dict[str, str] = Field(
        description="manifest dataset version id → dataset version id in this project"
    )
    allow_digest_mismatch: bool = False


@router.post(
    "/workflow-revisions/{revision_id}/exports",
    response_class=Response,
    responses={200: {"content": {"application/zip": {}}}},
)
def export_revision(
    revision_id: Id, body: ExportRequest, session: SessionDep, state: StateDep
) -> Response:
    manifest = revision_manifest(revision_id, session)
    data = None
    if body.include_data:
        data = {}
        for i in manifest.inputs:
            version, _ = get_version(session, i.dataset_version_id)
            data[i.dataset_version_id] = state.store.resolve(
                get_artifact(session, version.normalized_artifact_id).locator
            )
    bundle = build_bundle(manifest, data_files=data)
    rev, wf = _get_revision(session, revision_id)
    # Every other member's sha256, signed with the deployment key (P8.5). The other members
    # stay byte-for-byte reproducible; only this file differs between downloads (signed_at).
    bundle.files[signing.ZIP_MEMBER] = signing.sign_files(
        signing.load_signer(state.settings),
        dict(bundle.files),
        "workflow_export",
        revision_id=rev.id,
        project_id=wf.project_id,
        include_data=body.include_data,
    )
    name = f"axiom-workflow-{rev.id[:8]}-r{rev.version_number}{'-with-data' if body.include_data else ''}.zip"
    return Response(
        content=bundle.zip_bytes(),
        media_type="application/zip",
        headers={
            "Content-Disposition": f'attachment; filename="{name}"',
            "X-Content-Type-Options": "nosniff",
        },
    )


@router.post("/projects/{project_id}/workflow-imports", response_model=WorkflowOut, status_code=201)
def import_workflow(
    project_id: Id, body: WorkflowImportRequest, session: SessionDep, response: Response
) -> WorkflowOut:
    get_project(session, project_id)
    pinned = {i.dataset_version_id: i for i in body.manifest.inputs}
    if set(body.inputs) != set(pinned):
        raise EngineError(
            "input_mapping_incomplete",
            "Map every manifest input to a dataset version in this project.",
            {"expected": sorted(pinned)},
        )
    notes = []
    for src, local in body.inputs.items():
        version, dataset = get_version(session, local)
        if dataset.project_id != project_id:
            raise not_found("dataset version")
        if version.digest != pinned[src].digest:
            if not body.allow_digest_mismatch:
                raise EngineError(
                    "input_digest_mismatch",
                    f"Dataset version {local[:8]} is not the snapshot the workflow was built on (sha256 differs).",
                    {"input": src},
                )
            if DatasetSchema.model_validate(version.schema_json) != pinned[src].dataset_schema:
                raise EngineError(
                    "input_schema_mismatch",
                    f"Dataset version {local[:8]} has a different schema from the pinned input; it cannot replace it.",
                    {"input": src},
                )
            notes.append(
                f"input {src[:8]} replaced by {local[:8]} with a different sha256 (same schema)"
            )
    nodes = []
    for n in body.manifest.resolved_graph.nodes:
        if n.type == "dataset.source":
            src = str(n.config.get("dataset_version_id"))
            if src not in body.inputs:
                raise EngineError(
                    "invalid_manifest", f"Source node {n.id} is not pinned to a manifest input."
                )
            nodes.append(
                NodeSpec(
                    id=n.id,
                    type=n.type,
                    version=n.version,
                    config={"dataset_version_id": body.inputs[src]},
                )
            )
            continue
        nodes.append(n)
    graph = WorkflowGraph(nodes=nodes, edges=body.manifest.resolved_graph.edges)
    desc = f"Imported from portable manifest (workflow {body.manifest.workflow_name!r} revision {body.manifest.version_number}, graph {body.manifest.graph_digest[:19]}…)."
    if notes:
        desc += " " + "; ".join(notes) + "."
    wf = Workflow(
        id=new_id(),
        project_id=project_id,
        name=body.name,
        name_key=name_key(body.name),
        description=desc[:2000],
        draft_json=WorkflowDocument(graph=graph).model_dump(mode="json"),
    )
    session.add(wf)
    try:
        session.flush()
    except IntegrityError as exc:
        raise ApiError(
            409, "workflow_name_conflict", "A workflow with this name already exists."
        ) from exc
    create_revision(wf.id, DocumentBody(document=WorkflowDocument(graph=graph)), session, response)
    response.status_code = 201
    return _workflow_out(session, wf)
