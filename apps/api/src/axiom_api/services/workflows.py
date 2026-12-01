"""Workflow services shared by API routes and the runner.

* Source resolution: ``latest`` policies become exact dataset versions once, at validation
  or run submission; every source must belong to the workflow's project.
* DB-backed resolver/cache for the engine executor, scoped to one project so artifacts can
  never cross project boundaries.
"""

from __future__ import annotations

from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from axiom_api.persistence.db import new_id, session_scope
from axiom_api.persistence.models import Artifact, Dataset, DatasetVersion, NodeCacheEntry
from axiom_engine.contracts.schema import DatasetSchema
from axiom_engine.contracts.workflow import (
    OutputRef,
    PortType,
    ValidationIssue,
    ValidationReport,
    WorkflowGraph,
)
from axiom_engine.errors import EngineError
from axiom_engine.execution.planner import SOURCE_TYPE, validate_graph
from axiom_engine.nodes import builtin_registry

PARQUET = "application/vnd.apache.parquet"


def _version_in_project(
    session: Session, project_id: str, version_id: str
) -> DatasetVersion | None:
    version = session.get(DatasetVersion, version_id)
    if version is None:
        return None
    dataset = session.get(Dataset, version.dataset_id)
    if dataset is None or dataset.project_id != project_id or dataset.archived_at is not None:
        return None
    return version


def resolve_sources(
    session: Session, project_id: str, graph: WorkflowGraph
) -> tuple[WorkflowGraph, dict[str, Any], list[ValidationIssue]]:
    """Pin every source to an exact, project-owned version. Returns (graph, manifest, issues)."""
    resolved = graph.model_copy(deep=True)
    manifest: dict[str, Any] = {}
    issues: list[ValidationIssue] = []
    for node in resolved.nodes:
        if node.type != SOURCE_TYPE:
            continue
        cfg = node.config
        policy = cfg.get("version_policy", "pinned")
        version: DatasetVersion | None = None
        if policy == "latest":
            dataset = session.get(Dataset, str(cfg.get("dataset_id") or ""))
            if (
                dataset is None
                or dataset.project_id != project_id
                or dataset.archived_at is not None
            ):
                issues.append(
                    ValidationIssue(
                        code="dataset_not_found",
                        message="The source dataset does not exist in this project.",
                        node_id=node.id,
                    )
                )
                continue
            if not dataset.latest_version_id:
                issues.append(
                    ValidationIssue(
                        code="dataset_has_no_versions",
                        message="The source dataset has no versions.",
                        node_id=node.id,
                    )
                )
                continue
            version = session.get(DatasetVersion, dataset.latest_version_id)
        elif cfg.get("dataset_version_id"):
            version = _version_in_project(session, project_id, str(cfg["dataset_version_id"]))
            if version is None:
                issues.append(
                    ValidationIssue(
                        code="dataset_version_not_found",
                        message="The source dataset version does not exist in this project.",
                        node_id=node.id,
                    )
                )
                continue
        if version is None:
            continue
        node.config = {**cfg, "dataset_version_id": version.id, "dataset_id": version.dataset_id}
        manifest[node.id] = {
            "dataset_id": version.dataset_id,
            "dataset_version_id": version.id,
            "version_number": version.version_number,
            "digest": version.digest,
            "policy": policy,
        }
    return resolved, manifest, issues


def schema_lookup(session: Session, project_id: str) -> Any:
    def lookup(version_id: str) -> DatasetSchema | None:
        version = _version_in_project(session, project_id, version_id)
        return DatasetSchema.model_validate(version.schema_json) if version else None

    return lookup


def validate_for_project(
    session: Session, project_id: str, graph: WorkflowGraph
) -> tuple[ValidationReport, WorkflowGraph, dict[str, Any]]:
    resolved, manifest, issues = resolve_sources(session, project_id, graph)
    report = validate_graph(resolved, builtin_registry(), schema_lookup(session, project_id))
    if issues:
        flagged = {i.node_id for i in issues}
        errors = issues + [
            e
            for e in report.errors
            if not (e.node_id in flagged and e.code == "dataset_version_not_found")
        ]
        report = report.model_copy(
            update={"valid": False, "errors": errors, "graph_digest": graph.digest()}
        )
    else:
        report = report.model_copy(update={"graph_digest": graph.digest()})
    return report, resolved, manifest


class DbResolver:
    def __init__(self, sessions: sessionmaker[Session], project_id: str) -> None:
        self.sessions = sessions
        self.project_id = project_id
        self.version_artifacts: dict[str, str] = {}  # version id -> normalized artifact id

    def dataset_version(self, version_id: str) -> OutputRef:
        with session_scope(self.sessions) as s:
            version = _version_in_project(s, self.project_id, version_id)
            if version is None:
                raise EngineError(
                    "dataset_version_not_found", "The source dataset version is not available."
                )
            art = s.get(Artifact, version.normalized_artifact_id)
            if art is None:
                raise EngineError("artifact_missing", "The source snapshot artifact is missing.")
            self.version_artifacts[version_id] = art.id
            return OutputRef(
                port="table",
                port_type=PortType.TABLE,
                digest=art.digest,
                locator=art.locator,
                media_type=art.media_type,
                byte_size=art.byte_size,
                row_count=version.row_count,
                dataset_schema=DatasetSchema.model_validate(version.schema_json),
            )


class DbNodeCache:
    def __init__(self, sessions: sessionmaker[Session], project_id: str, run_id: str) -> None:
        self.sessions = sessions
        self.project_id = project_id
        self.run_id = run_id

    def lookup(self, key: str) -> list[OutputRef] | None:
        with session_scope(self.sessions) as s:
            entry = s.get(NodeCacheEntry, (self.project_id, key))
            return None if entry is None else [OutputRef.model_validate(o) for o in entry.outputs]

    def store(self, key: str, outputs: list[OutputRef]) -> None:
        with session_scope(self.sessions) as s:
            entry = s.get(NodeCacheEntry, (self.project_id, key))
            payload = [o.model_dump(mode="json") for o in outputs]
            if entry is None:
                s.add(
                    NodeCacheEntry(
                        project_id=self.project_id,
                        cache_key=key,
                        outputs=payload,
                        run_id=self.run_id,
                    )
                )
            else:
                entry.outputs = payload
                entry.run_id = self.run_id


def artifact_for_ref(session: Session, project_id: str, ref: OutputRef, run_id: str) -> Artifact:
    """Find (or register) the project's artifact row for a committed engine output."""
    existing = session.scalars(
        select(Artifact)
        .where(
            Artifact.project_id == project_id,
            Artifact.locator == ref.locator,
            Artifact.digest == ref.digest,
        )
        .order_by(Artifact.created_at)
        .limit(1)
    ).first()
    if existing is not None:
        return existing
    artifact = Artifact(
        id=new_id(),
        project_id=project_id,
        kind=f"node_output_{ref.port_type.value}",
        media_type=ref.media_type,
        digest=ref.digest,
        locator=ref.locator,
        byte_size=ref.byte_size,
        produced_by_run_id=run_id,
    )
    session.add(artifact)
    session.flush()
    return artifact
