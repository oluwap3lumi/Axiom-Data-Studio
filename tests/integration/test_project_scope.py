"""P8.3: job code sees one project only (sessions and artifact store)."""

from __future__ import annotations

from pathlib import Path

import pytest
from sqlalchemy import select, text, update

from axiom_api.persistence.db import new_id, session_scope
from axiom_api.persistence.models import (
    Artifact,
    AuditEvent,
    Dataset,
    NodeRun,
    Project,
    Run,
    User,
)
from axiom_api.persistence.scope import (
    ProjectScopedStore,
    ProjectScopeError,
    scoped_sessions,
    unclassified,
)
from axiom_api.services.catalog import add_artifact
from axiom_api.state import AppState

NODE = {"node_type": "t", "node_version": 1, "status": "succeeded", "position": 0}


def _project_with_data(state: AppState, tmp_path: Path, name: str) -> dict[str, str]:
    src = tmp_path / f"{name}.csv"
    src.write_text(f"secret\n{name}-value\n", encoding="utf-8")
    with session_scope(state.sessions) as s:
        project = Project(id=new_id(), name=name, name_key=new_id())
        s.add(project)
        s.flush()
        run = Run(
            id=new_id(),
            project_id=project.id,
            kind="dataset.import",
            status="succeeded",
            parameters={},
            input_manifest={},
            environment={},
        )
        s.add(run)
        s.flush()
        artifact = add_artifact(
            s,
            state.store,
            project_id=project.id,
            path=src,
            kind="raw",
            media_type="text/csv",
            run_id=run.id,
        )
        dataset = Dataset(id=new_id(), project_id=project.id, name=name, name_key=name)
        s.add(dataset)
        s.flush()
        return {
            "project": project.id,
            "run": run.id,
            "artifact": artifact.id,
            "locator": artifact.locator,
            "dataset": dataset.id,
        }


def test_every_table_has_a_scope_rule() -> None:
    assert unclassified() == []


def test_scoped_sessions_hide_and_protect_other_projects(state: AppState, tmp_path: Path) -> None:
    a = _project_with_data(state, tmp_path, "alpha")
    b = _project_with_data(state, tmp_path, "beta")
    sessions = scoped_sessions(state.sessions, a["project"])

    with session_scope(sessions, write=False) as s:
        # Reads: the other project's rows are not there, by id, by query or by join.
        assert s.get(Dataset, b["dataset"]) is None
        assert s.get(Project, b["project"]) is None
        assert s.get(Artifact, b["artifact"]) is None
        assert s.scalars(select(Dataset.id)).all() == [a["dataset"]]
        assert s.scalars(select(Project.id)).all() == [a["project"]]
        joined = select(Artifact.id).join(Run, Run.id == Artifact.produced_by_run_id)
        assert s.scalars(joined).all() == [a["artifact"]]
        # Tables jobs never need are invisible.
        assert s.scalars(select(User)).all() == []
        assert s.scalars(select(AuditEvent)).all() == []
        assert s.get(Dataset, a["dataset"]) is not None

    # Bulk UPDATE cannot reach the other project.
    with session_scope(sessions) as s:
        s.execute(update(Dataset).where(Dataset.id == b["dataset"]).values(name="hijacked"))
    with session_scope(state.sessions, write=False) as s:
        other = s.get(Dataset, b["dataset"])
        assert other is not None and other.name == "beta"

    def write(obj: object) -> None:
        with session_scope(sessions) as s:
            s.add(obj)

    # Writes into the other project are refused before anything reaches the database.
    with pytest.raises(ProjectScopeError):
        write(Dataset(id=new_id(), project_id=b["project"], name="x", name_key="x"))
    with pytest.raises(ProjectScopeError):  # a child row whose parent is elsewhere
        write(NodeRun(id=new_id(), run_id=b["run"], node_id="n", **NODE))
    with pytest.raises(ProjectScopeError):
        write(Project(id=new_id(), name="new", name_key=new_id()))
    with pytest.raises(ProjectScopeError):
        write(User(id=new_id(), subject="s", issuer="i", email="e@example.org"))
    with pytest.raises(ProjectScopeError), session_scope(sessions) as s:
        s.execute(text("SELECT * FROM datasets"))
    # Moving a visible row to another project is refused too.
    with pytest.raises(ProjectScopeError), session_scope(sessions) as s:
        mine = s.get(Dataset, a["dataset"])
        assert mine is not None
        mine.project_id = b["project"]
    with session_scope(state.sessions, write=False) as s:
        assert (
            s.scalar(select(Dataset.project_id).where(Dataset.id == a["dataset"])) == a["project"]
        )

    # Rows of the job's own project, including children through a parent, are writable.
    with session_scope(sessions) as s:
        s.add(NodeRun(id=new_id(), run_id=a["run"], node_id="n", **NODE))
        run = Run(
            id=new_id(),
            project_id=a["project"],
            kind="workflow.run",
            status="running",
            parameters={},
            input_manifest={},
            environment={},
        )
        s.add(run)
        s.flush()
        s.add(NodeRun(id=new_id(), run_id=run.id, node_id="m", **NODE))


def test_scoped_store_opens_only_the_projects_content(state: AppState, tmp_path: Path) -> None:
    a = _project_with_data(state, tmp_path, "alpha")
    b = _project_with_data(state, tmp_path, "beta")
    sessions = scoped_sessions(state.sessions, a["project"])
    job_staging = state.store.new_staging_dir()
    store = ProjectScopedStore(
        state.store.root,
        state.store.remote,
        sessions=sessions,
        project_id=a["project"],
        staging_root=job_staging,
    )
    assert store.resolve(a["locator"]).read_text(encoding="utf-8") == "secret\nalpha-value\n"
    with pytest.raises(ProjectScopeError) as err:
        store.resolve(b["locator"])
    assert err.value.code == "project_scope_violation"
    with pytest.raises(ProjectScopeError):
        store.verify(b["locator"], "sha256:" + "0" * 64)
    # Content this job stores itself is readable before its artifact row exists.
    new = store.new_staging_dir()
    assert new.parent == job_staging.resolve()
    (new / "out.txt").write_text("fresh", encoding="utf-8")
    blob = store.commit_file(new / "out.txt")
    assert store.resolve(blob.locator).read_text(encoding="utf-8") == "fresh"


def test_jobs_queued_from_job_code_get_a_global_queue_number(
    state: AppState, tmp_path: Path
) -> None:
    """An import job queues its profile job from a scoped session. The queue number must be
    unique across projects, not only within the job's own (found by the P8.5 load test)."""
    from axiom_api import jobs as jobq
    from axiom_api.persistence.models import Job

    a = _project_with_data(state, tmp_path, "qa")
    b = _project_with_data(state, tmp_path, "qb")
    with session_scope(state.sessions) as s:
        for _ in range(3):
            jobq.enqueue(s, project_id=a["project"], kind="dataset.profile", payload={})
    with session_scope(scoped_sessions(state.sessions, b["project"])) as s:
        job = jobq.enqueue(s, project_id=b["project"], kind="dataset.profile", payload={})
        seq = job.queue_seq
    with state.sessions() as s:
        assert seq == max(s.scalars(select(Job.queue_seq))) and seq >= 4
