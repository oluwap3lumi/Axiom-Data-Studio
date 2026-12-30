"""ADR-018 job cgroups against a fake cgroup v2 tree (logic only; the kernel behaviour is
covered on Linux CI by tests/integration/test_isolation.py with a delegated cgroup)."""

from __future__ import annotations

import os
from multiprocessing import Pipe
from pathlib import Path

import pytest

from axiom_runner import cgroups
from axiom_runner.child import ChildSpec, child_main
from tests.conftest import _local_settings

ME = 4242


def _cg(path: Path, procs: str = "", controllers: str = "cpu memory pids") -> Path:
    path.mkdir(parents=True, exist_ok=True)
    (path / "cgroup.controllers").write_text(controllers + "\n")
    (path / "cgroup.subtree_control").write_text("\n")
    (path / "cgroup.procs").write_text(procs)
    return path


def _proc_self(tmp_path: Path, rel: str) -> Path:
    f = tmp_path / "proc_self_cgroup"
    f.write_text(f"0::{rel}\n")
    return f


@pytest.fixture
def mount(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    # Real cgroup files exist already; the fake tree needs them created on first write.
    def write(path: Path, value: str) -> None:
        if path.name == "cgroup.subtree_control":
            have = path.read_text().split() if path.exists() else []
            path.write_text(" ".join([*have, value.lstrip("+")]))
        else:
            path.write_text(value)

    monkeypatch.setattr(cgroups, "_write", write)
    return _cg(tmp_path / "cgroup")


def test_explicit_root_is_validated_and_gets_the_memory_controller(mount: Path) -> None:
    root = _cg(mount / "axiom" / "jobs")
    job_root = cgroups.prepare(str(root), mount=mount, pid=ME)
    assert job_root.path == root
    assert "memory" in (root / "cgroup.subtree_control").read_text().split()


def test_explicit_root_outside_the_hierarchy_is_refused(mount: Path, tmp_path: Path) -> None:
    with pytest.raises(cgroups.CgroupError, match="absolute"):
        cgroups.prepare("relative/path", mount=mount, pid=ME)
    outside = _cg(tmp_path / "elsewhere" / "jobs")
    with pytest.raises(cgroups.CgroupError, match="must be under"):
        cgroups.prepare(str(outside), mount=mount, pid=ME)


def test_explicit_root_with_processes_or_without_memory_is_refused(mount: Path) -> None:
    busy = _cg(mount / "busy", procs="17\n")
    with pytest.raises(cgroups.CgroupError, match="must not contain processes"):
        cgroups.prepare(str(busy), mount=mount, pid=ME)
    nomem = _cg(mount / "nomem", controllers="cpu pids")
    with pytest.raises(cgroups.CgroupError, match="memory controller is not available"):
        cgroups.prepare(str(nomem), mount=mount, pid=ME)


def test_delegated_service_moves_itself_into_a_leaf(mount: Path, tmp_path: Path) -> None:
    svc = _cg(mount / "system.slice" / "axiom-runner.service", procs=f"{ME}\n")
    job_root = cgroups.prepare(
        None,
        mount=mount,
        proc_self=_proc_self(tmp_path, "/system.slice/axiom-runner.service"),
        pid=ME,
    )
    assert job_root.path == svc
    assert (svc / cgroups.RUNNER_LEAF / "cgroup.procs").read_text() == str(ME)
    assert "memory" in (svc / "cgroup.subtree_control").read_text().split()


def test_shared_cgroup_is_not_taken_over(mount: Path, tmp_path: Path) -> None:
    _cg(mount / "user.slice" / "session-1.scope", procs=f"{ME}\n99\n")
    with pytest.raises(cgroups.CgroupError, match="has other processes"):
        cgroups.prepare(
            None, mount=mount, proc_self=_proc_self(tmp_path, "/user.slice/session-1.scope"), pid=ME
        )


def test_root_cgroup_and_cgroup_v1_are_refused(mount: Path, tmp_path: Path) -> None:
    with pytest.raises(cgroups.CgroupError, match="root cgroup"):
        cgroups.prepare(None, mount=mount, proc_self=_proc_self(tmp_path, "/"), pid=ME)
    v1 = tmp_path / "v1"
    v1.write_text("12:memory:/x\n")
    with pytest.raises(cgroups.CgroupError, match="not in a cgroup v2"):
        cgroups.prepare(None, mount=mount, proc_self=v1, pid=ME)
    with pytest.raises(cgroups.CgroupError, match="no cgroup v2 hierarchy"):
        cgroups.prepare(None, mount=tmp_path / "missing", pid=ME)


def test_job_cgroup_sets_limits_reads_accounting_and_is_removed(mount: Path) -> None:
    root = cgroups.prepare(str(_cg(mount / "jobs")), mount=mount, pid=ME)
    jc = cgroups.JobCgroup(root, "0123abcd-0000-4000-8000-000000000000", 700 * 2**20)
    assert jc.relative == "/jobs/axiom-job-0123abcd-0000-4000-8000-000000000000"
    assert (jc.path / "memory.max").read_text() == str(700 * 2**20)
    (jc.path / "memory.peak").write_text("123456\n")
    (jc.path / "memory.events").write_text("low 0\nhigh 0\nmax 3\noom 1\noom_kill 1\n")
    assert jc.peak_memory() == 123456 and jc.oom_killed()
    for f in jc.path.iterdir():
        f.unlink()  # the kernel removes interface files with the directory
    jc.close()
    assert not jc.path.exists()


def test_job_cgroup_names_are_restricted(mount: Path) -> None:
    root = cgroups.prepare(str(_cg(mount / "jobs")), mount=mount, pid=ME)
    with pytest.raises(cgroups.CgroupError, match="invalid job id"):
        cgroups.JobCgroup(root, "../../escape", 1)


def test_child_refuses_to_run_outside_its_cgroup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fail closed: if the runner did not place the job process, no job code runs."""
    monkeypatch.setattr(cgroups, "wait_until_placed", lambda expected, timeout_s=10.0: False)
    ran: list[bool] = []
    monkeypatch.setattr("axiom_runner.child._storage", lambda spec: ran.append(True))
    control_r, _control_w = Pipe(duplex=False)
    results_r, results_w = Pipe(duplex=False)
    spec = ChildSpec(
        job_id="j",
        run_id="r",
        project_id="p",
        kind="test.ok",
        payload={},
        staging=str(tmp_path),
        settings=_local_settings(tmp_path),
        memory_limit_bytes=2**30,
        duckdb_memory_limit="600MB",
        handlers_module="tests.runner_test_handlers",
        cgroup="/jobs/axiom-job-j",
    )
    env_before = dict(os.environ)
    child_main(control_r, results_w, spec)
    message = results_r.recv()
    assert message["status"] == "failed"
    assert message["error"][0] == "memory_limit_unavailable"
    assert ran == [] and dict(os.environ) == env_before
