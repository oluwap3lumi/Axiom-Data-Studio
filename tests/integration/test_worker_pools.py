"""P8.3: worker pools: a runner takes only its pool's jobs; moving a project moves its queue."""

from __future__ import annotations

import json
from dataclasses import replace
from typing import Any

import pytest
from sqlalchemy import select

from axiom_api import admin
from axiom_api import jobs as jobq
from axiom_api.auth.audit import verify_chain
from axiom_api.persistence.db import new_id, session_scope
from axiom_api.persistence.models import AuditEvent, Job, Project
from axiom_api.services.pools import list_pools, set_project_pool
from axiom_api.settings import Settings
from axiom_api.state import AppState
from axiom_engine.errors import EngineError
from axiom_runner.handlers import JobContext
from axiom_runner.worker import Runner
from tests import server_storage


def _ok(ctx: JobContext) -> dict[str, Any]:
    return {"project": ctx.project_id}


def _project(state: AppState, name: str, pool: str | None = None) -> str:
    with session_scope(state.sessions) as s:
        p = Project(id=new_id(), name=name, name_key=new_id())
        s.add(p)
        s.flush()
        if pool:
            set_project_pool(s, p.id, pool)
        return p.id


def _enqueue(state: AppState, project_id: str) -> str:
    with session_scope(state.sessions) as s:
        return jobq.enqueue(s, project_id=project_id, kind="test.ok", payload={}).id


def _runner(state: AppState, pool: str) -> Runner:
    pooled = replace(state, settings=replace(state.settings, worker_pool=pool))
    return Runner(pooled, handlers={"test.ok": _ok})


def test_runners_take_only_their_pools_jobs(state: AppState) -> None:
    red = _project(state, "red", "red")
    blue = _project(state, "blue", "blue")
    plain = _project(state, "plain")
    blue_job = _enqueue(state, blue)  # oldest overall
    red_jobs = [_enqueue(state, red), _enqueue(state, red)]
    plain_job = _enqueue(state, plain)

    red_runner, blue_runner = _runner(state, "red"), _runner(state, "blue")
    assert [red_runner.run_once(), red_runner.run_once(), red_runner.run_once()] == [
        *red_jobs,
        None,
    ]
    assert blue_runner.run_once() == blue_job
    assert blue_runner.run_once() is None
    assert _runner(state, "default").run_once() == plain_job
    with session_scope(state.sessions, write=False) as s:
        jobs = {j.id: j for j in s.scalars(select(Job))}
    assert {jobs[j].pool for j in red_jobs} == {"red"}
    assert jobs[blue_job].pool == "blue" and jobs[plain_job].pool == "default"
    assert all(j.state == "succeeded" for j in jobs.values())


def test_moving_a_project_moves_its_queued_jobs(state: AppState) -> None:
    pid = _project(state, "mover")
    other = _project(state, "stays")
    done = _enqueue(state, pid)
    assert _runner(state, "default").run_once() == done
    waiting = [_enqueue(state, pid), _enqueue(state, pid)]
    untouched = _enqueue(state, other)
    with session_scope(state.sessions) as s:
        change = set_project_pool(s, pid, "gpu")
    assert (change.previous, change.pool, change.moved_jobs) == ("default", "gpu", 2)
    with session_scope(state.sessions, write=False) as s:
        pools = {j.id: j.pool for j in s.scalars(select(Job))}
        rows = {r.pool: r for r in list_pools(s)}
    assert [pools[j] for j in waiting] == ["gpu", "gpu"]
    assert pools[done] == "default" and pools[untouched] == "default"  # finished, other project
    assert (rows["gpu"].projects, rows["gpu"].queued_jobs) == (1, 2)
    assert (rows["default"].projects, rows["default"].queued_jobs) == (1, 1)
    # New jobs of the project follow it.
    assert _runner(state, "gpu").run_once() == waiting[0]
    later = _enqueue(state, pid)
    with session_scope(state.sessions, write=False) as s:
        assert s.scalar(select(Job.pool).where(Job.id == later)) == "gpu"

    with session_scope(state.sessions) as s, pytest.raises(EngineError) as bad:
        set_project_pool(s, pid, "Not A Pool")
    assert bad.value.code == "invalid_pool"
    with session_scope(state.sessions) as s, pytest.raises(EngineError) as missing:
        set_project_pool(s, new_id(), "gpu")
    assert missing.value.code == "project_not_found"


def test_admin_pool_commands_are_audited(
    state: AppState,
    settings: Settings,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    for name, value in server_storage.env_for(settings).items():
        monkeypatch.setenv(name, value)
    pid = _project(state, "audited")
    _enqueue(state, pid)
    home = str(settings.home)

    assert admin.main(["set-pool", pid, "secure", "--home", home]) == 0
    change = json.loads(capsys.readouterr().out)
    assert change == {"project_id": pid, "previous": "default", "pool": "secure", "moved_jobs": 1}
    assert admin.main(["pools", "--home", home]) == 0
    listed = {r["pool"]: r for r in json.loads(capsys.readouterr().out)}
    assert listed["secure"] == {"pool": "secure", "projects": 1, "queued_jobs": 1}
    assert admin.main(["set-pool", pid, "BAD POOL", "--home", home]) == 2
    assert "invalid_pool" in capsys.readouterr().err

    with session_scope(state.sessions, write=False) as s:
        events = s.scalars(select(AuditEvent).where(AuditEvent.action == "admin set-pool")).all()
        assert len(events) == 1
        assert events[0].project_id == pid
        target = dict(events[0].target)
        assert target.pop("operator") and target.pop("host")  # ADR-029: who ran it, where
        assert target == {"pool": "secure", "previous": "default", "moved_jobs": "1"}
        assert verify_chain(s).ok


@pytest.mark.parametrize(
    ("change", "message"),
    [
        ({"worker_pool": "Bad Pool"}, "AXIOM_WORKER_POOL"),
        ({"worker_pool": ""}, "AXIOM_WORKER_POOL"),
        ({"job_sandbox": "required", "job_isolation": "inline"}, "AXIOM_JOB_SANDBOX=required"),
    ],
)
def test_pool_and_sandbox_settings_are_validated(
    settings: Settings, change: dict[str, str], message: str
) -> None:
    with pytest.raises(ValueError, match=message):
        replace(settings, **change).validated()  # type: ignore[arg-type]
