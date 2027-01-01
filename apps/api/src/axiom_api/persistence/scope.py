"""Project scope for job code (P8.3): sessions and an artifact store that see one project.

Job handlers receive a session factory and a store built here instead of the unrestricted
ones. This is a guard against bugs in job code reading or changing another project's data;
it runs inside the job process and is not a boundary against code that is already
compromised (see ``axiom_runner.sandbox`` and the worker pools for that).

* **Reads** (ORM SELECT, UPDATE, DELETE, ``Session.get`` and relationship loads) get a
  criterion on every entity: rows of other projects are simply not there, the same answer
  the API gives to non-members. Tables a job never needs (users, sessions, members, audit,
  copilot) are invisible.
* **Writes** are checked before every flush: a row of another project, or a child row whose
  parent is not in the project, raises ``project_scope_violation`` and nothing is written.
* **Raw SQL** (``text()``) and ORM bulk INSERT statements are refused.
* **Artifact content** can only be opened through a locator that an artifact of the project
  references (or that this job itself stored).

Every mapped class must be classified below; an unclassified one makes scoped sessions
refuse to start, so a new table cannot silently bypass the scope.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from sqlalchemy import event, false, select
from sqlalchemy.orm import ORMExecuteState, Session, sessionmaker, with_loader_criteria
from sqlalchemy.sql import Select
from sqlalchemy.sql.elements import ColumnElement, TextClause

from axiom_api.jobs import NEXT_QUEUE_SEQ
from axiom_api.persistence.db import make_session_factory, session_scope
from axiom_api.persistence.models import (
    AdminGrant,
    AnalysisResult,
    Artifact,
    ArtifactSignature,
    AuditCheckpoint,
    AuditEvent,
    AuthRequest,
    Base,
    Connection,
    ConnectorSecret,
    CopilotAction,
    CopilotConversation,
    CopilotMessage,
    Dataset,
    DatasetSource,
    DatasetVersion,
    DecisionBrief,
    DecisionModel,
    DecisionModelRevision,
    DecisionRun,
    Job,
    LineageEdge,
    ModelPrediction,
    ModelVersion,
    NodeCacheEntry,
    NodeRun,
    OpsRun,
    ProfileReport,
    Project,
    ProjectMember,
    QualAnnotation,
    QualCodebook,
    QualCodebookRevision,
    QualDocument,
    QualityReportRecord,
    QualMemo,
    Report,
    ReportRender,
    Run,
    RunnerInstance,
    Schedule,
    ScheduleOccurrence,
    Upload,
    User,
    UserSession,
    Workflow,
    WorkflowRevision,
)
from axiom_engine.errors import EngineError
from axiom_engine.storage.local import BlobRemote, LocalArtifactStore, StoredBlob

# Rows that carry their project directly.
DIRECT: tuple[type[Base], ...] = (
    AnalysisResult,
    Artifact,
    Connection,
    Dataset,
    DatasetSource,
    DecisionBrief,
    DecisionModel,
    DecisionRun,
    Job,
    ModelPrediction,
    ModelVersion,
    NodeCacheEntry,
    QualAnnotation,
    QualCodebook,
    QualDocument,
    QualMemo,
    Report,
    Run,
    Schedule,
    Upload,
    Workflow,
)
# Rows that belong to a project through a parent: class -> (foreign key attribute, parent).
VIA: dict[type[Base], tuple[str, type[Base]]] = {
    DatasetVersion: ("dataset_id", Dataset),
    ProfileReport: ("dataset_version_id", DatasetVersion),
    QualityReportRecord: ("dataset_version_id", DatasetVersion),
    QualCodebookRevision: ("codebook_id", QualCodebook),
    DecisionModelRevision: ("model_id", DecisionModel),
    ReportRender: ("report_id", Report),
    ScheduleOccurrence: ("schedule_id", Schedule),
    WorkflowRevision: ("workflow_id", Workflow),
    NodeRun: ("run_id", Run),
    LineageEdge: ("run_id", Run),
}
# Never needed by jobs: invisible and read-only. Connector secrets are here too: the runner
# decrypts the one secret a connector job needs and hands it to that job. Signatures are
# written by the runner process after a job finishes, never by job code (P8.5).
DENIED: tuple[type[Base], ...] = (
    AdminGrant,
    ArtifactSignature,
    AuditCheckpoint,
    AuditEvent,
    AuthRequest,
    ConnectorSecret,
    CopilotAction,
    CopilotConversation,
    CopilotMessage,
    OpsRun,
    ProjectMember,
    RunnerInstance,
    User,
    UserSession,
)


class ProjectScopeError(EngineError):
    def __init__(self, what: str) -> None:
        super().__init__(
            "project_scope_violation",
            "The job tried to use data outside its project.",
            {"target": what},
        )


def unclassified() -> list[str]:
    """Mapped classes with no scope rule (must be empty)."""
    known = {Project, *DIRECT, *VIA, *DENIED}
    return sorted(m.class_.__name__ for m in Base.registry.mappers if m.class_ not in known)


def _visible_ids(cls: type[Base], project_id: str) -> Select[Any]:
    key: Any = cls.id  # type: ignore[attr-defined]
    if cls is Project:
        return select(key).where(Project.id == project_id)
    if cls in DIRECT:
        return select(key).where(cls.project_id == project_id)  # type: ignore[attr-defined]
    attr, parent = VIA[cls]
    return select(key).where(getattr(cls, attr).in_(_visible_ids(parent, project_id)))


def _criterion(cls: type[Base], project_id: str) -> ColumnElement[bool]:
    if cls is Project:
        return Project.id == project_id
    if cls in DIRECT:
        column: Any = cls.project_id  # type: ignore[attr-defined]
        return column == project_id  # type: ignore[no-any-return]
    if cls in VIA:
        attr, parent = VIA[cls]
        return getattr(cls, attr).in_(_visible_ids(parent, project_id))  # type: ignore[no-any-return]
    return false()


def scoped_sessions(factory: sessionmaker[Session], project_id: str) -> sessionmaker[Session]:
    """A session factory on the same engine whose sessions only see ``project_id``."""
    missing = unclassified()
    if missing:
        raise RuntimeError(f"tables without a project scope rule: {', '.join(missing)}")
    scoped = make_session_factory(factory.kw["bind"])
    classes: list[type[Base]] = [Project, *DIRECT, *VIA, *DENIED]
    options = [
        with_loader_criteria(cls, _criterion(cls, project_id), include_aliases=True)
        for cls in classes
    ]

    def on_execute(state: ORMExecuteState) -> None:
        statement = state.statement
        if isinstance(statement, TextClause) or state.is_from_statement:
            raise ProjectScopeError("raw SQL")
        if state.is_insert:
            raise ProjectScopeError("bulk insert")
        if statement is NEXT_QUEUE_SEQ:
            return  # the global queue number (see axiom_api.jobs.NEXT_QUEUE_SEQ)
        if state.is_select or state.is_update or state.is_delete:
            state.statement = statement.options(*options)

    def before_flush(session: Session, _ctx: Any, _instances: Any) -> None:
        pending = list(session.new)
        for obj in (*pending, *session.dirty, *session.deleted):
            _check_write(session, obj, project_id, pending)

    event.listen(scoped, "do_orm_execute", on_execute)
    event.listen(scoped, "before_flush", before_flush)
    return scoped


def _check_write(session: Session, obj: object, project_id: str, pending: list[object]) -> None:
    cls = type(obj)
    name = cls.__name__
    if cls in DENIED:
        raise ProjectScopeError(name)
    if cls is Project:
        if obj in pending or getattr(obj, "id", None) != project_id:
            raise ProjectScopeError(name)
        return
    if cls in DIRECT:
        if getattr(obj, "project_id", None) != project_id:
            raise ProjectScopeError(name)
        return
    if cls not in VIA:
        raise ProjectScopeError(name)
    attr, parent = VIA[cls]
    parent_id = getattr(obj, attr)
    if any(isinstance(p, parent) and getattr(p, "id", None) == parent_id for p in pending):
        return  # the parent is new in this flush and is checked itself
    with session.no_autoflush:
        found = session.scalar(
            _visible_ids(parent, project_id).where(parent.id == parent_id)  # type: ignore[attr-defined]
        )
    if found is None:
        raise ProjectScopeError(name)


class ProjectScopedStore(LocalArtifactStore):
    """The artifact store as seen by one project's job.

    ``resolve`` (and ``verify``, which uses it) opens only content that an artifact of the
    project references, or that this store stored itself during the job. Staging space is
    the job's own directory.
    """

    def __init__(
        self,
        root: Path,
        remote: BlobRemote | None,
        *,
        sessions: sessionmaker[Session],
        project_id: str,
        staging_root: Path | None = None,
    ) -> None:
        super().__init__(root, remote, staging_root=staging_root)
        self._sessions = sessions
        self._project_id = project_id
        self._allowed: set[str] = set()

    def commit_file(self, src: Path) -> StoredBlob:
        blob = super().commit_file(src)
        self._allowed.add(blob.locator)
        return blob

    def resolve(self, locator: str) -> Path:
        if locator not in self._allowed:
            with session_scope(self._sessions, write=False) as s:
                found = s.scalar(select(Artifact.id).where(Artifact.locator == locator).limit(1))
            if found is None:
                raise ProjectScopeError("artifact content")
            self._allowed.add(locator)
        return super().resolve(locator)
