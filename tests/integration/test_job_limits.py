"""ADR-026: job resource limits, fairness between projects, and worker termination.

Real spawned job processes. Disk limits, fairness and termination run on every platform;
fork bombs need the Linux sandbox (seccomp); task and CPU limits need a delegated cgroup
(CI provides one, see scripts/ci-job-cgroup.sh).
"""

from __future__ import annotations

import os
import pickle
import subprocess
import sys
import time
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from axiom_api import jobs as jobq
from axiom_api.persistence.db import new_id, session_scope
from axiom_api.persistence.models import Job, Project, Run
from axiom_api.settings import Settings
from axiom_api.state import AppState
from axiom_runner import sandbox
from axiom_runner.isolation import LINUX
from axiom_runner.worker import OWNERS_DIR, Runner, pid_alive

CGROUP_ROOT = os.environ.get("AXIOM_JOB_CGROUP_ROOT")
SANDBOX = sandbox.capability() == "full"
REPO = Path(__file__).resolve().parents[2]

pytestmark = pytest.mark.timeout(300)


def _state(settings: Settings, **kw: Any) -> AppState:
    args: dict[str, Any] = {
        "job_isolation": "process",
        "runner_handlers": "tests.runner_test_handlers",
        "job_timeout_s": 120,
        "cancel_grace_s": 1.0,
        "job_memory_mb": 1024,
        "job_heartbeat_seconds": 1,
    }
    return AppState.build(replace(settings, **(args | kw)))


def _project(state: AppState) -> str:
    with session_scope(state.sessions) as s:
        p = Project(id=new_id(), name="limits", name_key=new_id())
        s.add(p)
        return p.id


def _enqueue(state: AppState, kind: str, payload: dict[str, Any], project: str = "") -> str:
    pid = project or _project(state)
    with session_scope(state.sessions) as s:
        return jobq.enqueue(s, project_id=pid, kind=kind, payload=payload).id


def _done(state: AppState, job_id: str) -> tuple[Job, dict[str, Any]]:
    with session_scope(state.sessions, write=False) as s:
        job = s.get(Job, job_id)
        assert job is not None
        run = s.get(Run, job.run_id)
        assert run is not None
        s.expunge_all()
        return job, dict(run.resource_usage or {})


def _job_dirs(state: AppState) -> list[Path]:
    root = state.store.root / "staging"
    return [p for p in root.iterdir() if not p.name.startswith(".")] if root.exists() else []


def test_staging_disk_limit_stops_the_job_and_cleans_up(settings: Settings) -> None:
    state = _state(settings, job_disk_mb=64)
    job_id = _enqueue(state, "test.fill", {"files": 4, "mb": 20, "wait": 60})
    Runner(state).run_once()
    job, usage = _done(state, job_id)
    assert job.state == "failed", job.error_message
    assert job.error_code == "disk_limit_exceeded"
    assert usage["disk_limit_bytes"] == 64 * 2**20
    assert usage["staging_peak_bytes"] > 64 * 2**20
    assert _job_dirs(state) == []


@pytest.mark.skipif(not LINUX, reason="RLIMIT_FSIZE is Linux-only")
def test_a_single_file_beyond_the_disk_limit_is_refused(settings: Settings) -> None:
    state = _state(settings, job_disk_mb=64)
    job_id = _enqueue(state, "test.fill", {"files": 1, "mb": 100, "wait": 0})
    Runner(state).run_once()
    job, _usage = _done(state, job_id)
    assert job.state == "failed"
    assert job.error_code == "disk_limit_exceeded", job.error_message


@pytest.mark.skipif(not SANDBOX, reason="needs the Linux sandbox (Landlock + seccomp)")
def test_fork_bombs_cannot_start(settings: Settings) -> None:
    state = _state(settings, job_sandbox="required")
    job_id = _enqueue(state, "test.forkbomb", {"attempts": 200})
    Runner(state).run_once()
    job, usage = _done(state, job_id)
    assert job.state == "succeeded", (job.error_code, job.error_message)
    assert job.result == {"forked": 0, "errors": [1]}  # EPERM every time
    assert usage["sandbox"]["system_calls"]["processes"].startswith("fork")


@pytest.mark.skipif(not (LINUX and CGROUP_ROOT), reason="needs a delegated cgroup (CI sets one)")
def test_thread_bombs_stop_at_the_task_limit(settings: Settings) -> None:
    state = _state(settings, job_max_tasks=32, job_cgroup="required")
    job_id = _enqueue(state, "test.threads", {"limit": 500})
    Runner(state).run_once()
    job, usage = _done(state, job_id)
    assert job.state == "succeeded", (job.error_code, job.error_message)
    assert job.result is not None
    assert job.result["started"] < 32 and job.result["error"], job.result
    assert usage["cgroup"]["limits"]["pids.max"] == "32"
    assert usage["cgroup"].get("tasks_refused", 1) > 0, usage


@pytest.mark.skipif(not (LINUX and CGROUP_ROOT), reason="needs a delegated cgroup (CI sets one)")
def test_cpu_limit_throttles_a_busy_job(settings: Settings) -> None:
    state = _state(settings, job_cpus=0.2, job_cgroup="required")
    job_id = _enqueue(state, "test.spin", {"seconds": 3})
    Runner(state).run_once()
    job, usage = _done(state, job_id)
    assert job.state == "succeeded"
    assert usage["cgroup"]["limits"]["cpu.max"] == "20000 100000"
    assert usage["cgroup"]["cpu_nr_throttled"] > 0, usage
    # 3 s of wall time at 0.2 CPU: well under 3 s of CPU time.
    assert usage["cgroup"]["cpu_usage_usec"] < 2_000_000, usage


def test_one_project_cannot_take_every_slot(settings: Settings) -> None:
    state = AppState.build(settings)
    busy, other = _project(state), _project(state)
    first = [_enqueue(state, "test.ok", {}, busy) for _ in range(3)]
    later = _enqueue(state, "test.ok", {}, other)
    claimed = []
    with session_scope(state.sessions) as s:
        for _ in range(4):
            job = jobq.claim_next(s, owner="t", lease_seconds=60, per_project=2)
            claimed.append(job.id if job else None)
    # Two of the busy project's jobs, then the other project's, then nothing until one ends.
    assert claimed == [first[0], first[1], later, None]
    with session_scope(state.sessions) as s:
        assert jobq.claim_next(s, owner="t", lease_seconds=60, per_project=0) is not None


def test_default_project_share_leaves_a_slot_for_others(settings: Settings) -> None:
    assert replace(settings, max_concurrent_jobs=4).effective_max_jobs_per_project == 3
    assert replace(settings, max_concurrent_jobs=1).effective_max_jobs_per_project == 1
    assert replace(settings, max_jobs_per_project=2).effective_max_jobs_per_project == 2


def _wait(predicate: Any, timeout: float, what: str) -> Any:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        value = predicate()
        if value:
            return value
        time.sleep(0.2)
    raise AssertionError(f"timed out waiting for {what}")


def test_worker_termination_kills_the_job_and_the_next_runner_recovers(
    settings: Settings, tmp_path: Path
) -> None:
    """The runner process is killed mid-job (SIGKILL / TerminateProcess): its job process
    dies with it, the next runner removes the job's staging, marks the job interrupted
    and still runs new jobs inside the same limits and sandbox."""
    state = _state(settings, job_lease_seconds=5, scheduler_enabled=False)
    pickled = tmp_path / "runner-settings.pickle"
    pickled.write_bytes(pickle.dumps(state.settings))
    job_id = _enqueue(state, "test.hang", {"seconds": 600})
    env = {**os.environ, "PYTHONPATH": str(REPO)}
    proc = subprocess.Popen([sys.executable, "-m", "tests.runner_process", str(pickled)], env=env)
    try:
        pid_file = _wait(
            lambda: next((d / "pid" for d in _job_dirs(state) if (d / "pid").exists()), None),
            120,
            "the job process to start",
        )
        child = int(pid_file.read_text(encoding="ascii"))
        assert pid_alive(child)
        proc.kill()
        proc.wait(30)
        _wait(lambda: not pid_alive(child), 30, "the job process to die with its runner")
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(30)
    assert _job_dirs(state), "the killed runner could not clean up"
    time.sleep(6)  # the lease (5 s) expires
    runner = Runner(state)
    runner.maintenance()
    assert _job_dirs(state) == []
    assert not any((state.store.root / OWNERS_DIR).iterdir())
    assert job_id in runner.recover()
    job, _usage = _done(state, job_id)
    assert job.state == "interrupted"
    # The restarted runner applies the same controls to new jobs.
    again = _enqueue(state, "test.ok", {})
    runner.run_once()
    job, usage = _done(state, again)
    assert job.state == "succeeded"
    assert usage["isolation"] == "process"
    assert usage["sandbox"]["mode"] == state.settings.job_sandbox
    if SANDBOX:
        assert usage["sandbox"]["mechanism"].startswith("landlock"), usage
