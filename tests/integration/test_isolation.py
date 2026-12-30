"""Process isolation: hard timeout, forced/cooperative cancellation, memory budget, crash,
staging cleanup, resource reporting and concurrency (real spawned processes)."""

from __future__ import annotations

import os
import threading
import time
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from axiom_api import jobs as jobq
from axiom_api.persistence.db import new_id, session_scope
from axiom_api.persistence.models import Job, Project, Run
from axiom_api.settings import Settings
from axiom_api.state import AppState
from axiom_runner.isolation import LINUX, WINDOWS
from axiom_runner.worker import Runner
from tests.conftest import FIXTURES

CGROUP_ROOT = os.environ.get("AXIOM_JOB_CGROUP_ROOT")

pytestmark = pytest.mark.timeout(240)


@pytest.fixture
def iso_state(settings: Settings) -> AppState:
    return AppState.build(
        replace(
            settings,
            job_isolation="process",
            runner_handlers="tests.runner_test_handlers",
            job_timeout_s=60,
            cancel_grace_s=1.0,
            job_memory_mb=1024,
            job_heartbeat_seconds=1,
        )
    )


def _project(state: AppState) -> str:
    with session_scope(state.sessions) as s:
        p = Project(id=new_id(), name="iso", name_key=new_id())
        s.add(p)
        return p.id


def _enqueue(state: AppState, kind: str, payload: dict[str, Any] | None = None) -> str:
    pid = _project(state)
    with session_scope(state.sessions) as s:
        return jobq.enqueue(s, project_id=pid, kind=kind, payload=payload or {}).id


def _job_and_run(state: AppState, job_id: str) -> tuple[Job, Run]:
    with session_scope(state.sessions) as s:
        job = s.get(Job, job_id)
        assert job is not None
        run = s.get(Run, job.run_id)
        assert run is not None
        s.expunge_all()
        return job, run


def _staging_dirs(state: AppState) -> int:
    return sum(1 for _ in (state.store.root / "staging").iterdir())


def _cancel(state: AppState, job_id: str) -> str:
    with session_scope(state.sessions) as s:
        job = s.get(Job, job_id)
        assert job is not None
        return jobq.request_cancel(s, job).state


def test_success_runs_in_a_separate_process_with_usage(iso_state: AppState) -> None:
    job_id = _enqueue(iso_state, "test.ok", {"echo": 42})
    before = _staging_dirs(iso_state)
    assert Runner(iso_state).run_once() == job_id
    job, run = _job_and_run(iso_state, job_id)
    assert job.state == "succeeded" and job.result is not None
    assert job.result["echo"] == 42 and job.result["pid"] != os.getpid()
    usage = run.resource_usage or {}
    assert usage["isolation"] == "process" and usage["terminated"] is None
    assert usage["memory_limit_bytes"] == 1024 * 1024 * 1024
    if WINDOWS:
        assert usage["memory_enforcement"].startswith("hard: windows job object")
        assert usage["peak_memory_source"] == "windows job object accounting"
    elif LINUX and CGROUP_ROOT:
        assert usage["memory_enforcement"].startswith("hard: cgroup v2")
        assert usage["peak_memory_source"] == "cgroup memory.peak"
    elif LINUX:
        assert usage["memory_enforcement"].startswith("hard: RLIMIT_AS")
    assert usage["peak_memory_bytes"] and usage["peak_memory_bytes"] > 10 * 1024 * 1024
    assert _staging_dirs(iso_state) == before


def test_hard_timeout_terminates_the_process(iso_state: AppState) -> None:
    state = AppState.build(replace(iso_state.settings, job_timeout_s=3))
    job_id = _enqueue(state, "test.hang", {"seconds": 600})
    started = time.monotonic()
    Runner(state).run_once()
    elapsed = time.monotonic() - started
    job, run = _job_and_run(state, job_id)
    assert job.state == "failed" and job.error_code == "job_timeout"
    assert (run.resource_usage or {})["terminated"] == "job_timeout"
    assert elapsed < 60  # killed, not waited for 600 s


def test_forced_cancellation_after_grace(iso_state: AppState) -> None:
    job_id = _enqueue(iso_state, "test.hang", {"seconds": 600})
    t = threading.Thread(target=Runner(iso_state).run_once)
    t.start()
    time.sleep(4)  # let it start
    assert _cancel(iso_state, job_id) == "running"  # not cancelled until it actually stops
    t.join(60)
    job, run = _job_and_run(iso_state, job_id)
    assert job.state == "cancelled" and "grace" in (job.error_message or "")
    assert (run.resource_usage or {})["terminated"] == "cancel_forced"


def test_cooperative_cancellation(iso_state: AppState, tmp_path: Path) -> None:
    # The marker lies outside the job sandbox (which would refuse it); this test is about
    # cancellation, so it runs without the sandbox (sandbox tests: test_job_sandbox.py).
    iso_state = AppState.build(replace(iso_state.settings, job_sandbox="off"))
    marker = tmp_path / "started"
    job_id = _enqueue(iso_state, "test.sleep", {"seconds": 120, "started_marker": str(marker)})
    t = threading.Thread(target=Runner(iso_state).run_once)
    t.start()
    deadline = time.monotonic() + 60  # job-process start-up time varies with machine load
    while not marker.exists() and time.monotonic() < deadline:
        time.sleep(0.05)
    assert marker.exists(), "the handler never started"
    _cancel(iso_state, job_id)
    t.join(60)
    job, run = _job_and_run(iso_state, job_id)
    assert job.state == "cancelled" and job.error_message == "The job was cancelled."
    assert (run.resource_usage or {})["terminated"] is None  # stopped on its own, not killed


@pytest.mark.skipif(not (WINDOWS or LINUX), reason="memory limits are advisory on this OS")
def test_memory_budget_is_enforced(iso_state: AppState) -> None:
    state = AppState.build(replace(iso_state.settings, job_memory_mb=700))
    job_id = _enqueue(state, "test.alloc", {"mb": 3000})
    Runner(state).run_once()
    job, _ = _job_and_run(state, job_id)
    assert job.state == "failed", job.result
    assert job.error_code == "memory_limit_exceeded", (job.error_code, job.error_message)


def test_crash_is_recorded_and_staging_removed(iso_state: AppState) -> None:
    before = _staging_dirs(iso_state)
    job_id = _enqueue(iso_state, "test.crash")
    Runner(iso_state).run_once()
    job, run = _job_and_run(iso_state, job_id)
    assert job.state == "failed" and job.error_code == "job_process_crashed"
    assert (run.resource_usage or {})["exit_code"] == 3
    assert _staging_dirs(iso_state) == before


def test_concurrent_slots_run_jobs_in_parallel(iso_state: AppState) -> None:
    state = AppState.build(
        replace(iso_state.settings, max_concurrent_jobs=2, runner_poll_seconds=0.2)
    )
    ids = [_enqueue(state, "test.sleep", {"seconds": 8}) for _ in range(2)]
    runner = Runner(state)
    t = threading.Thread(target=runner.serve, daemon=True)
    started = time.monotonic()
    t.start()
    states: list[str] = []
    overlap = False
    while time.monotonic() < started + 120:
        states = [_job_and_run(state, i)[0].state for i in ids]
        overlap = overlap or states == ["running", "running"]
        if all(s == "succeeded" for s in states):
            break
        time.sleep(0.3)
    runner.stop_event.set()
    t.join(30)
    assert states == ["succeeded", "succeeded"]
    assert overlap, "both jobs should have been running at the same time"


def test_real_import_and_profile_in_isolated_processes(
    client: TestClient, settings: Settings
) -> None:
    """The production handlers work end to end inside spawned processes."""
    from tests.integration.test_api_workflows import ORDER_TYPES, _import
    from tests.integration.test_api_workflows import _project as api_project

    iso = AppState.build(replace(settings, job_isolation="process", job_memory_mb=2048))
    runner = Runner(iso)
    pid = api_project(client, "Isolated")
    ds = _import(client, runner, pid, FIXTURES / "orders.csv", "orders", types=ORDER_TYPES)
    v = ds["latest_version"]
    assert v["row_count"] == 8
    prof = client.get(f"/api/v1/dataset-versions/{v['id']}/profile").json()
    assert prof["envelope"]["result"]["row_count"] == 8
    run = client.get(f"/api/v1/runs/{prof['run_id']}").json()
    assert run["resource_usage"]["isolation"] == "process"


def test_out_of_memory_classification() -> None:
    """Under RLIMIT_AS, allocation failures can surface as loader/OS errors, not MemoryError
    (observed on Linux CI: SciPy import 'failed to map segment from shared object')."""
    from axiom_runner.child import _is_out_of_memory

    linux_ci = ImportError(
        "/x/scipy/_lib/_uarray/_uarray.cpython-311-x86_64-linux-gnu.so: "
        "failed to map segment from shared object"
    )
    assert _is_out_of_memory(linux_ci)
    assert _is_out_of_memory(OSError(12, "Cannot allocate memory"))
    try:
        try:
            raise MemoryError
        except MemoryError as inner:
            raise RuntimeError("wrapped") from inner
    except RuntimeError as wrapped:
        assert _is_out_of_memory(wrapped)
    assert not _is_out_of_memory(ValueError("bad input"))
    assert not _is_out_of_memory(ImportError("No module named 'x'"))


def test_cgroup_required_fails_closed_without_one(iso_state: AppState) -> None:
    """ADR-018: with AXIOM_JOB_CGROUP=required the runner refuses to start rather than run
    jobs with a weaker memory limit."""
    state = AppState.build(
        replace(iso_state.settings, job_cgroup="required", job_cgroup_root="/sys/fs/cgroup/none")
    )
    with pytest.raises(RuntimeError, match="AXIOM_JOB_CGROUP=required"):
        Runner(state)


def test_cgroup_off_uses_the_fallback(iso_state: AppState) -> None:
    runner = Runner(AppState.build(replace(iso_state.settings, job_cgroup="off")))
    assert runner.job_root is None and runner.cgroup_reason == "AXIOM_JOB_CGROUP=off"


def test_job_processes_get_capped_native_thread_pools(iso_state: AppState) -> None:
    """Native math libraries otherwise start (and reserve memory for) a thread per core."""
    Runner(iso_state)
    assert os.environ["OPENBLAS_NUM_THREADS"] == str(iso_state.settings.duckdb_threads)
    assert os.environ["MALLOC_ARENA_MAX"] == "2"


@pytest.mark.skipif(not (LINUX and CGROUP_ROOT), reason="needs a delegated cgroup (CI sets one)")
def test_cgroup_limits_resident_memory_and_is_removed(iso_state: AppState) -> None:
    """The kernel enforces the budget on resident memory: a job using well under its budget
    runs regardless of reserved address space, one over it is stopped, and job cgroups are
    removed afterwards."""
    runner = Runner(iso_state)
    assert runner.job_root is not None
    ok = _enqueue(iso_state, "test.ok", {"echo": 1})
    big = _enqueue(iso_state, "test.alloc", {"mb": 3000})
    runner.run_once()
    runner.run_once()
    job, run = _job_and_run(iso_state, ok)
    assert job.state == "succeeded"
    assert (run.resource_usage or {})["memory_enforcement"].startswith("hard: cgroup v2")
    job, run = _job_and_run(iso_state, big)
    assert job.error_code == "memory_limit_exceeded", (job.error_code, job.error_message)
    peak = (run.resource_usage or {})["peak_memory_bytes"]
    assert peak is not None and peak <= 1024 * 1024 * 1024
    left = [p.name for p in runner.job_root.path.iterdir() if p.name.startswith("axiom-job-")]
    assert left == []
