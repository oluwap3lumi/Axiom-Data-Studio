"""ADR-026: production runner hardening (pure logic; enforcement is tested in integration
and on Linux CI)."""

from __future__ import annotations

import json
import os
import stat
import sys
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from axiom_api.settings import Settings
from axiom_engine.storage.local import force_rmtree
from axiom_runner import cgroups, hardening, sandbox, seccomp
from axiom_runner.worker import cleanup_abandoned_staging, disk_usage, sandbox_held
from tests.conftest import SERVER_KEYS, _local_settings

POSIX = os.name == "posix"


# --- seccomp -----------------------------------------------------------------------------
@pytest.mark.parametrize("arch", [seccomp.X86_64, seccomp.AARCH64], ids=lambda a: a.name)
@pytest.mark.parametrize("allow_unix", [False, True])
def test_seccomp_filter_decisions(arch: seccomp.Arch, allow_unix: bool) -> None:
    prog = seccomp.build(arch, allow_unix=allow_unix)
    n, audit = arch.numbers, arch.audit

    def run(name: str | int, arg0: int = 0, arch_audit: int = audit) -> int:
        nr = n[name] if isinstance(name, str) else name
        return seccomp.evaluate(prog, nr, arch_audit, arg0)

    eperm = seccomp.RET_ERRNO | seccomp.EPERM
    assert run(0) == seccomp.RET_ALLOW  # an ordinary call (read / io_setup)
    pthread_flags = 0x3D0F00  # CLONE_VM|FS|FILES|SIGHAND|THREAD|SYSVSEM|SETTLS|*_TID
    assert run("clone", pthread_flags) == seccomp.RET_ALLOW
    assert run("clone", 0x11) == eperm  # SIGCHLD: fork()
    assert run("clone", 0x4111) == eperm  # vfork-style (posix_spawn)
    assert run("clone", seccomp.CLONE_THREAD | 0x10000000) == eperm  # thread + new user ns
    assert run("clone3") == seccomp.RET_ERRNO | seccomp.ENOSYS  # falls back to clone
    for name in seccomp.DENIED:
        if name in n:
            assert run(name) == eperm, name
    assert run("socket", seccomp.AF_INET) == seccomp.RET_ALLOW
    assert run("socket", seccomp.AF_INET6) == seccomp.RET_ALLOW
    unix = seccomp.RET_ALLOW if allow_unix else seccomp.RET_ERRNO | seccomp.EAFNOSUPPORT
    assert run("socket", seccomp.AF_UNIX) == unix
    assert run("socket", 16) == seccomp.RET_ERRNO | seccomp.EAFNOSUPPORT  # netlink
    assert run("socket", 17) == seccomp.RET_ERRNO | seccomp.EAFNOSUPPORT  # packet
    assert run(0, arch_audit=0x40000003) == seccomp.RET_KILL_PROCESS  # i386 ABI
    if arch.x32:
        assert run(0x40000000) == eperm


def test_seccomp_numbers_are_the_kernel_headers() -> None:
    """Spot checks against asm/unistd_64.h and asm-generic/unistd.h (checked in ADR-026)."""
    x86 = {"clone": 56, "fork": 57, "execve": 59, "ptrace": 101, "socket": 41, "bpf": 321}
    arm = {"clone": 220, "execve": 221, "ptrace": 117, "socket": 198, "bpf": 280}
    assert {k: seccomp.X86_64.numbers[k] for k in x86} == x86
    assert {k: seccomp.AARCH64.numbers[k] for k in arm} == arm
    assert "fork" not in seccomp.AARCH64.numbers  # aarch64 has clone only
    for arch in (seccomp.X86_64, seccomp.AARCH64):
        values = list(arch.numbers.values())
        assert len(values) == len(set(values)), arch.name


def test_seccomp_refuses_unknown_architectures(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(seccomp.platform, "machine", lambda: "riscv64")
    assert seccomp.current_arch() is None
    with pytest.raises(seccomp.SeccompError, match="riscv64"):
        seccomp.apply()


# --- sandbox policy ----------------------------------------------------------------------
def _policy(home: Path, **kw: Any) -> sandbox.Policy:
    args: dict[str, Any] = {
        "home": home,
        "staging": home / "staging" / "job",
        "database_url": None,
        "database_ca_file": None,
        "s3_bucket": "",
        "s3_endpoint": "",
        "s3_ca_file": None,
        "s3_keys": True,
    }
    return sandbox.policy_for(**(args | kw))


def test_etc_is_granted_only_entry_by_entry(tmp_path: Path) -> None:
    home = tmp_path / "home"
    home.mkdir()
    policy = _policy(home)
    assert "/etc" not in policy.read
    assert all(not p.startswith("/etc/axiom") for p in policy.read)
    for path in policy.read:
        if path.startswith("/etc/"):
            assert any(path == e or path.startswith(e + "/") for e in sandbox.ETC_ALLOWED)


def test_unix_socket_databases_allow_unix_sockets(tmp_path: Path) -> None:
    tcp = _policy(tmp_path, database_url="postgresql://u@db.internal:5432/axiom")
    sock = _policy(tmp_path, database_url="postgresql://u@/axiom?unix_sock=/run/pg/.s.PGSQL")
    assert not tcp.unix_sockets and sock.unix_sockets


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="Linux /proc")
def test_sandbox_refuses_a_process_with_other_threads(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sandbox, "landlock_abi", lambda: 4)
    monkeypatch.setattr(sandbox, "thread_count", lambda: 3)
    with pytest.raises(sandbox.SandboxError, match="3 threads"):
        sandbox.apply(sandbox.Policy())


def test_required_sandbox_reports_are_checked() -> None:
    linux = {"mechanism": "landlock (ABI 6)", "system_calls": {"mechanism": "seccomp-bpf"}}
    assert sandbox_held("auto", None) and sandbox_held("off", {})
    assert not sandbox_held("required", None)
    assert not sandbox_held("required", {"mode": "required", "mechanism": "none"})
    if sys.platform.startswith("linux"):
        assert sandbox_held("required", linux)
        assert not sandbox_held("required", {"mechanism": "landlock (ABI 6)"})  # no seccomp


# --- settings ----------------------------------------------------------------------------
def _server(tmp_path: Path, **kw: Any) -> Settings:
    keys = {k: v for k, v in SERVER_KEYS.items() if k != "allow_unsandboxed_jobs"}
    return replace(
        _local_settings(tmp_path),
        auth_mode="oidc",
        public_url="https://axiom.example.org",
        oidc_issuer="https://id.example.org",
        oidc_client_id="axiom",
        **(keys | kw),
    )


def test_server_mode_requires_sandboxed_limited_jobs(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="AXIOM_JOB_ISOLATION=process") as err:
        _server(tmp_path).validated()
    assert "AXIOM_JOB_SANDBOX=required" in str(err.value)
    assert "AXIOM_JOB_CGROUP=required" in str(err.value)
    ok = _server(tmp_path, job_isolation="process", job_sandbox="required", job_cgroup="required")
    assert ok.validated() is ok
    waived = _server(tmp_path, allow_unsandboxed_jobs=True)
    assert waived.validated() is waived  # test suites only


@pytest.mark.parametrize(
    ("field", "value", "message"),
    [
        ("job_max_tasks", 4, "AXIOM_JOB_MAX_TASKS"),
        ("job_disk_mb", 1, "AXIOM_JOB_DISK_MB"),
        ("max_jobs_per_project", -1, "AXIOM_MAX_JOBS_PER_PROJECT"),
        ("job_cpus", -1.0, "AXIOM_JOB_CPUS"),
        ("job_network", "none", "AXIOM_JOB_NETWORK"),
    ],
)
def test_job_limits_are_validated(tmp_path: Path, field: str, value: Any, message: str) -> None:
    with pytest.raises(ValueError, match=message):
        replace(_local_settings(tmp_path), **{field: value}).validated()


def test_job_limit_settings_from_the_environment(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    for name, value in {
        "AXIOM_HOME": str(tmp_path),
        "AXIOM_JOB_MAX_TASKS": "64",
        "AXIOM_JOB_CPUS": "1.5",
        "AXIOM_JOB_DISK_MB": "2048",
        "AXIOM_MAX_JOBS_PER_PROJECT": "2",
        "AXIOM_JOB_NETWORK": "host",
    }.items():
        monkeypatch.setenv(name, value)
    s = Settings.from_env()
    assert (s.job_max_tasks, s.job_cpus, s.job_disk_mb) == (64, 1.5, 2048)
    assert (s.max_jobs_per_project, s.job_network) == (2, "host")
    assert replace(s, job_cpus=0, duckdb_threads=3).effective_job_cpus == 3.0


# --- cgroups -----------------------------------------------------------------------------
def _cg(path: Path, controllers: str = "cpu memory pids") -> Path:
    path.mkdir(parents=True, exist_ok=True)
    (path / "cgroup.controllers").write_text(controllers + "\n")
    (path / "cgroup.subtree_control").write_text("\n")
    (path / "cgroup.procs").write_text("")
    return path


@pytest.fixture
def mount(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    def write(path: Path, value: str) -> None:
        if path.name == "cgroup.subtree_control":
            have = path.read_text().split() if path.exists() else []
            path.write_text(" ".join([*have, value.lstrip("+")]))
        else:
            path.write_text(value)

    monkeypatch.setattr(cgroups, "_write", write)
    return _cg(tmp_path / "cgroup")


def test_job_cgroups_get_task_and_cpu_limits(mount: Path) -> None:
    root = cgroups.prepare(str(_cg(mount / "jobs")), mount=mount, pid=1)
    assert root.controllers == {"memory", "pids", "cpu"}
    assert set((mount / "jobs" / "cgroup.subtree_control").read_text().split()) == {
        "memory",
        "pids",
        "cpu",
    }
    jc = cgroups.JobCgroup(
        root, "0123abcd-0000-4000-8000-000000000001", 2**30, max_tasks=64, cpus=1.5
    )
    assert (jc.path / "pids.max").read_text() == "64"
    assert (jc.path / "cpu.max").read_text() == "150000 100000"
    assert jc.limits == {"memory.max": str(2**30), "pids.max": "64", "cpu.max": "150000 100000"}
    (jc.path / "cpu.stat").write_text("usage_usec 900\nnr_throttled 4\nthrottled_usec 77\n")
    (jc.path / "pids.events").write_text("max 12\n")
    (jc.path / "pids.peak").write_text("64\n")
    assert jc.accounting() == {
        "cpu_usage_usec": 900,
        "cpu_nr_throttled": 4,
        "cpu_throttled_usec": 77,
        "tasks_peak": 64,
        "tasks_refused": 12,
    }


def test_missing_controllers_are_reported_not_invented(mount: Path) -> None:
    root = cgroups.prepare(str(_cg(mount / "jobs", "memory")), mount=mount, pid=1)
    assert root.controllers == {"memory"}
    jc = cgroups.JobCgroup(root, "0123abcd-0000-4000-8000-000000000002", 2**30, max_tasks=64)
    assert "pids.max" not in jc.limits and not (jc.path / "pids.max").exists()


def test_sweep_removes_only_job_cgroups_left_behind(mount: Path) -> None:
    jobs = _cg(mount / "jobs")
    root = cgroups.prepare(str(jobs), mount=mount, pid=1)
    leftover = jobs / "axiom-job-0123abcd-0000-4000-8000-000000000003"
    leftover.mkdir()
    (jobs / "axiom-runner").mkdir()
    (jobs / "something-else").mkdir()
    assert cgroups.sweep(root) == 1
    assert not leftover.exists()
    assert (jobs / "axiom-runner").exists() and (jobs / "something-else").exists()


def test_service_limits_are_the_tightest_ancestor(mount: Path) -> None:
    service = _cg(mount / "system.slice" / "axiom-runner@a.service")
    (service / "memory.max").write_text(str(8 * 2**30))
    (service / "pids.max").write_text("512")
    (mount / "system.slice" / "memory.max").write_text("max")
    jobs = _cg(service / "jobs")
    (jobs / "memory.max").write_text("max")
    root = cgroups.prepare(str(jobs), mount=mount, pid=1)
    assert cgroups.service_limits(root) == {"memory.max": 8 * 2**30, "pids.max": 512}


def test_inspect_changes_nothing(mount: Path) -> None:
    jobs = _cg(mount / "jobs", "memory pids")
    root = cgroups.inspect(str(jobs), mount=mount)
    assert root.controllers == {"memory", "pids"}
    assert (jobs / "cgroup.subtree_control").read_text() == "\n"


def test_cgroup_capacity_checks(mount: Path, tmp_path: Path) -> None:
    service = _cg(mount / "svc")
    (service / "memory.max").write_text(str(3 * 2**30))
    (service / "pids.max").write_text("200")
    root = cgroups.prepare(str(_cg(service / "jobs")), mount=mount, pid=1)
    s = replace(_local_settings(tmp_path), max_concurrent_jobs=2, job_memory_mb=1024)
    checks = {c.name: c for c in hardening._cgroup_checks(s, root)}
    assert checks["cgroup"].ok
    assert checks["service_memory"].ok  # 2 x 1 GiB + 512 MiB <= 3 GiB
    assert not checks["service_tasks"].ok  # 2 x 128 + 64 > 200
    s = replace(s, job_memory_mb=2048)
    checks = {c.name: c for c in hardening._cgroup_checks(s, root)}
    assert not checks["service_memory"].ok
    assert not hardening._cgroup_checks(s, None)[0].ok


# --- host checks -------------------------------------------------------------------------
@pytest.mark.skipif(not POSIX, reason="POSIX ownership and modes")
def test_pool_home_must_be_private_owned_and_dedicated(tmp_path: Path) -> None:
    home = tmp_path / "pool-a"
    home.mkdir(mode=0o700)
    os.chmod(home, 0o700)
    checks = {c.name: c for c in hardening.check_home(home, "a", create_marker=True)}
    assert checks["home"].ok and checks["pool_home"].ok
    assert (home / hardening.POOL_MARKER).read_text() == "a\n"
    other = {c.name: c for c in hardening.check_home(home, "b", create_marker=True)}
    assert not other["pool_home"].ok and "'a'" in other["pool_home"].detail
    os.chmod(home, 0o750)  # noqa: S103 - the unsafe mode under test
    open_home = {c.name: c for c in hardening.check_home(home, "a", create_marker=False)}
    assert not open_home["home"].ok and "0750" in open_home["home"].detail
    link = tmp_path / "link"
    link.symlink_to(home)
    assert not hardening.check_home(link, "a", create_marker=False)[0].ok


def test_check_mode_does_not_claim_the_home(tmp_path: Path) -> None:
    home = tmp_path / "pool"
    home.mkdir()
    checks = hardening.check_home(home, "p", create_marker=False)
    assert not (home / hardening.POOL_MARKER).exists()
    assert any(c.name == "pool_home" and "unclaimed" in c.detail for c in checks)


@pytest.mark.skipif(sys.platform.startswith("linux"), reason="non-Linux behaviour")
def test_production_runners_need_linux(tmp_path: Path) -> None:
    checks = hardening.run_checks(_local_settings(tmp_path), None)
    assert [c.name for c in hardening.failures(checks)] == ["linux"]


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="Linux host checks")
def test_host_checks_flag_root_groups_and_sockets(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(hardening, "_groups", lambda: ["axiom-pool-a", "docker"])
    sock = tmp_path / "docker.sock"
    sock.write_text("")
    monkeypatch.setattr(hardening, "PRIVILEGED_SOCKETS", (str(sock),))
    home = tmp_path / "home"
    home.mkdir(mode=0o700)
    s = replace(_local_settings(tmp_path), home=home)
    checks = {c.name: c for c in hardening.run_checks(s, None)}
    assert not checks["groups"].ok and "docker" in checks["groups"].detail
    assert not checks["host_sockets"].ok
    assert checks["user"].ok == (os.geteuid() != 0)
    assert not checks["cgroup"].ok


def test_runner_check_command_prints_json(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from axiom_runner import main

    monkeypatch.setenv("AXIOM_HOME", str(tmp_path / "home"))
    (tmp_path / "home").mkdir()
    with pytest.raises(SystemExit) as code:
        main.main(["--check"])
    out = json.loads(capsys.readouterr().out)
    assert code.value.code == (0 if out["ok"] else 1)
    names = {c["name"] for c in out["checks"]}
    assert names == {"linux"} if not sys.platform.startswith("linux") else "user" in names
    assert not (tmp_path / "home" / hardening.POOL_MARKER).exists()  # read-only


# --- cleanup -----------------------------------------------------------------------------
@pytest.mark.skipif(not POSIX, reason="POSIX permissions")
def test_force_rmtree_removes_trees_a_job_locked(tmp_path: Path) -> None:
    root = tmp_path / "staging" / "job"
    locked = root / "a" / "b"
    locked.mkdir(parents=True)
    (locked / "f").write_text("x")
    os.chmod(locked, 0)
    os.chmod(root / "a", stat.S_IRUSR | stat.S_IXUSR)
    outside = tmp_path / "keep.txt"
    outside.write_text("keep")
    (root / "link").symlink_to(outside)
    assert force_rmtree(root)
    assert not root.exists() and outside.read_text() == "keep"


def test_abandoned_staging_of_dead_runners_is_removed(tmp_path: Path) -> None:
    import socket

    staging = tmp_path / "staging"
    owners = tmp_path / "staging-owners"
    staging.mkdir()
    owners.mkdir(parents=True)
    host = socket.gethostname()
    for name, record in (
        ("dead", f"{host} 999999999"),
        ("alive", f"{host} {os.getpid()}"),
        ("elsewhere", "another-host 1"),
        ("garbled", "not a record"),
    ):
        (staging / name).mkdir()
        (staging / name / "data").write_text("x")
        (owners / name).write_text(record)
    assert cleanup_abandoned_staging(staging) == 1
    assert not (staging / "dead").exists() and not (owners / "dead").exists()
    for name in ("alive", "elsewhere", "garbled"):
        assert (staging / name).exists()


def test_disk_usage_never_follows_links(tmp_path: Path) -> None:
    root = tmp_path / "job"
    root.mkdir()
    (root / "data").write_bytes(b"\1" * 200_000)
    big = tmp_path / "big"
    big.write_bytes(b"\1" * 5_000_000)
    try:
        (root / "link").symlink_to(big)
    except OSError:
        pytest.skip("symbolic links need a privilege on this Windows account")
    assert 150_000 < disk_usage(root) < 1_000_000
