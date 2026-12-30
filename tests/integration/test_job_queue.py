"""Durable job queue: transitions, atomic claim, heartbeat, cancel, recovery, retry."""

from __future__ import annotations

import datetime as dt
import threading
import time
from typing import Any

import pytest
from sqlalchemy.exc import OperationalError

from axiom_api import jobs as jobq
from axiom_api.jobs import JobState
from axiom_api.persistence.db import new_id, session_scope, utcnow
from axiom_api.persistence.models import Job, Project, Run
from axiom_api.state import AppState
from axiom_engine.errors import EngineError
from axiom_runner.handlers import JobContext
from axiom_runner.worker import Runner


def _project(state: AppState) -> str:
    with session_scope(state.sessions) as s:
        p = Project(id=new_id(), name="Q", name_key=new_id())
        s.add(p)
        return p.id


def _enqueue(state: AppState, project_id: str, kind: str = "test.noop") -> str:
    with session_scope(state.sessions) as s:
        return jobq.enqueue(s, project_id=project_id, kind=kind, payload={"x": 1}).id


def _job(state: AppState, job_id: str) -> Job:
    with session_scope(state.sessions) as s:
        job = s.get(Job, job_id)
        assert job is not None
        s.expunge(job)
        return job


def test_transition_table() -> None:
    jobq.check_transition(JobState.QUEUED, JobState.RUNNING)
    jobq.check_transition(JobState.RUNNING, JobState.INTERRUPTED)
    for terminal in jobq.TERMINAL_STATES:
        for target in JobState:
            with pytest.raises(jobq.InvalidTransitionError):
                jobq.check_transition(terminal, target)
    with pytest.raises(jobq.InvalidTransitionError):
        jobq.check_transition(JobState.QUEUED, JobState.SUCCEEDED)


def test_claim_is_fifo_and_exclusive(state: AppState) -> None:
    pid = _project(state)
    ids = [_enqueue(state, pid) for _ in range(3)]
    with session_scope(state.sessions) as s:
        first = jobq.claim_next(s, owner="a", lease_seconds=30)
        assert first is not None and first.id == ids[0]
        assert first.state == JobState.RUNNING and first.lease_owner == "a"
        run = s.get(Run, first.run_id)
        assert run is not None and run.status == JobState.RUNNING


def test_concurrent_claims_never_double_claim(state: AppState) -> None:
    pid = _project(state)
    ids = {_enqueue(state, pid) for _ in range(20)}
    claimed: list[str] = []
    lock = threading.Lock()

    def worker(name: str) -> None:
        while True:
            with session_scope(state.sessions) as s:
                job = jobq.claim_next(s, owner=name, lease_seconds=30)
            if job is None:
                return
            with lock:
                claimed.append(job.id)

    threads = [threading.Thread(target=worker, args=(f"w{i}",)) for i in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert sorted(claimed) == sorted(ids)  # every job exactly once


def test_heartbeat_and_lost_lease(state: AppState) -> None:
    pid = _project(state)
    jid = _enqueue(state, pid)
    with session_scope(state.sessions) as s:
        jobq.claim_next(s, owner="a", lease_seconds=30)
    with session_scope(state.sessions) as s:
        assert jobq.heartbeat(s, job_id=jid, owner="a", lease_seconds=30) is False
        assert jobq.heartbeat(s, job_id=jid, owner="intruder", lease_seconds=30) is None
        assert not jobq.finish(s, job_id=jid, owner="intruder", state=JobState.SUCCEEDED)


def test_recover_stale_marks_interrupted_and_retry_links(state: AppState) -> None:
    pid = _project(state)
    jid = _enqueue(state, pid)
    with session_scope(state.sessions) as s:
        jobq.claim_next(s, owner="crashed", lease_seconds=1)
    with session_scope(state.sessions) as s:
        later = utcnow() + dt.timedelta(seconds=5)
        assert jobq.recover_stale(s, now=later) == [jid]
    job = _job(state, jid)
    assert job.state == JobState.INTERRUPTED and job.error_code == "interrupted"
    with session_scope(state.sessions) as s:
        old = s.get(Job, jid)
        assert old is not None
        new = jobq.retry(s, old)
        assert new.retry_of == jid and new.attempt == 2 and new.state == JobState.QUEUED
        new_run = s.get(Run, new.run_id)
        assert new_run is not None and new_run.retry_of == old.run_id
        with pytest.raises(jobq.InvalidTransitionError):
            jobq.retry(s, new)  # queued jobs are not retryable


def test_cancel_queued_is_immediate(state: AppState) -> None:
    pid = _project(state)
    jid = _enqueue(state, pid)
    with session_scope(state.sessions) as s:
        job = s.get(Job, jid)
        assert job is not None
        assert jobq.request_cancel(s, job).state == JobState.CANCELLED
    with session_scope(state.sessions) as s:
        assert jobq.claim_next(s, owner="a", lease_seconds=30) is None


def test_runner_success_failure_and_env(state: AppState) -> None:
    pid = _project(state)

    def ok(ctx: JobContext) -> dict[str, Any]:
        return {"echo": ctx.payload["x"]}

    def bad(ctx: JobContext) -> dict[str, Any]:
        raise EngineError("boom", "Safe failure message.", {"n": 1})

    def crash(ctx: JobContext) -> dict[str, Any]:
        raise RuntimeError("secret internals /path/to/file")

    runner = Runner(state, {"t.ok": ok, "t.bad": bad, "t.crash": crash})
    a, b, c = (_enqueue(state, pid, k) for k in ("t.ok", "t.bad", "t.crash"))
    for _ in range(3):
        assert runner.run_once() is not None
    assert runner.run_once() is None
    ja, jb, jc = _job(state, a), _job(state, b), _job(state, c)
    assert ja.state == JobState.SUCCEEDED and ja.result == {"echo": 1}
    assert jb.state == JobState.FAILED and jb.error_code == "boom"
    assert jb.error_details == {"n": 1}
    assert jc.state == JobState.FAILED and jc.error_code == "internal_error"
    assert "secret" not in (jc.error_message or "")
    with session_scope(state.sessions) as s:
        run = s.get(Run, ja.run_id)
        assert run is not None and run.environment_hash and "duckdb" in run.environment


def test_runner_cooperative_cancellation(state: AppState) -> None:
    pid = _project(state)
    started = threading.Event()

    def slow(ctx: JobContext) -> dict[str, Any]:
        started.set()
        for _ in range(200):  # up to ~10 s
            ctx.exec_ctx.check_cancelled()
            time.sleep(0.05)
        return {"finished": True}

    runner = Runner(state, {"t.slow": slow})
    jid = _enqueue(state, pid, "t.slow")
    t = threading.Thread(target=runner.run_once)
    t.start()
    assert started.wait(5)
    with session_scope(state.sessions) as s:
        job = s.get(Job, jid)
        assert job is not None
        flagged = jobq.request_cancel(s, job)
        # still running until the runner confirms
        assert flagged.state == JobState.RUNNING and flagged.cancel_requested
    t.join(15)
    assert _job(state, jid).state == JobState.CANCELLED


def test_periodic_recovery_survives_a_locked_database(
    state: AppState, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """Regression: a write lock held past the busy timeout made recover() raise in the serve
    loop, which stopped the runner (and the launcher with it)."""
    runner = Runner(state)

    def locked() -> list[str]:
        raise OperationalError("BEGIN IMMEDIATE", {}, Exception("database is locked"))

    monkeypatch.setattr(runner, "recover", locked)
    runner.recover_safely()  # logged, not raised
    assert "stale-job recovery failed" in caplog.text
