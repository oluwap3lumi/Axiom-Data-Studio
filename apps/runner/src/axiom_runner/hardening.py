"""Host checks for production runners (ADR-026).

A runner in server mode refuses to start when any check fails, and ``axiom-runner --check``
prints the same checks as JSON (exit code 1 on a failure) so operators can verify a host
before enabling the service. The checks look at this process and this host; they cannot see
other hosts, the firewall's rules or whether two pools share an OS user on purpose.

What a production runner must not have:

* root, any effective capability, or membership in a group that grants host control
  (``docker``, ``lxd``, ``libvirt``, ``sudo``, ``wheel``, ``adm``, ``disk``, ``kvm``,
  ``shadow``, ``systemd-journal``);
* access to a container-engine or VM socket (Docker, containerd, Podman, CRI-O, LXD,
  libvirt), which would amount to root on the host;
* an ``AXIOM_HOME`` that other users can open, that it does not own, or that another pool
  has claimed (``.axiom-pool`` marker).

What it must have: Linux, Landlock (ABI 4 for TCP port rules unless ``AXIOM_JOB_NETWORK=
host``), a seccomp architecture, a delegated cgroup with the memory, pids and cpu
controllers, and service limits (systemd ``MemoryMax``/``TasksMax``) that hold every slot's
job budget plus the runner.
"""

from __future__ import annotations

import contextlib
import importlib
import os
import stat
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

from axiom_api.settings import Settings
from axiom_runner import cgroups, sandbox, seccomp
from axiom_runner.isolation import LINUX

# POSIX-only os functions, through an untyped handle so this module type-checks on Windows.
_os: Any = os
MiB = 1024 * 1024
POOL_MARKER = ".axiom-pool"
PRIVILEGED_GROUPS = (
    "root",
    "docker",
    "lxd",
    "libvirt",
    "sudo",
    "wheel",
    "adm",
    "disk",
    "kvm",
    "shadow",
    "systemd-journal",
)
PRIVILEGED_SOCKETS = (
    "/var/run/docker.sock",
    "/run/docker.sock",
    "/run/containerd/containerd.sock",
    "/run/podman/podman.sock",
    "/var/run/crio/crio.sock",
    "/var/snap/lxd/common/lxd/unix.socket",
    "/var/lib/lxd/unix.socket",
    "/var/run/libvirt/libvirt-sock",
)
RUNNER_HEADROOM = 512 * MiB  # the runner process itself, below the service's MemoryMax
TASK_HEADROOM = 64


@dataclass(frozen=True)
class Check:
    name: str
    ok: bool
    detail: str
    warning: bool = False  # reported, but does not stop the runner


def _status_field(name: str) -> str | None:
    with contextlib.suppress(OSError):
        for line in Path("/proc/self/status").read_text(encoding="ascii").splitlines():
            key, _, value = line.partition(":")
            if key == name:
                return value.strip()
    return None


def _user_sockets() -> tuple[str, ...]:
    uid = os.getuid() if hasattr(os, "getuid") else -1
    return (f"/run/user/{uid}/docker.sock", f"/run/user/{uid}/podman/podman.sock")


def _groups() -> list[str]:
    grp: Any = importlib.import_module("grp")  # POSIX only
    names = []
    for gid in {_os.getegid(), *_os.getgroups()}:
        try:
            names.append(grp.getgrgid(gid).gr_name)
        except KeyError:
            names.append(str(gid))
    return names


def check_home(home: Path, pool: str, *, create_marker: bool) -> list[Check]:
    """The pool's AXIOM_HOME: owned by this user, closed to others, claimed by this pool."""
    out: list[Check] = []
    try:
        st = home.lstat()
    except FileNotFoundError:
        return [Check("home", False, f"AXIOM_HOME {home} does not exist")]
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode):
        return [Check("home", False, f"AXIOM_HOME {home} must be a real directory")]
    problems = []
    if hasattr(os, "geteuid") and st.st_uid != _os.geteuid():
        problems.append("is not owned by the runner's user")
    if os.name == "posix" and st.st_mode & 0o077:
        problems.append(f"is open to other users (mode {stat.S_IMODE(st.st_mode):04o})")
    out.append(
        Check(
            "home",
            not problems,
            f"AXIOM_HOME {home} " + ("; ".join(problems) if problems else "is private"),
        )
    )
    marker = home / POOL_MARKER
    try:
        claimed = marker.read_text(encoding="ascii").strip()
    except FileNotFoundError:
        claimed = None
    except (OSError, UnicodeDecodeError):
        return [*out, Check("pool_home", False, f"{marker} cannot be read")]
    if claimed is None and create_marker:
        try:
            fd = os.open(marker, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        except FileExistsError:
            claimed = marker.read_text(encoding="ascii").strip()
        else:
            with os.fdopen(fd, "w", encoding="ascii") as f:
                f.write(pool + "\n")
            claimed = pool
    if claimed is None:
        out.append(Check("pool_home", True, f"unclaimed; the runner will claim it for '{pool}'"))
    elif claimed != pool:
        out.append(
            Check(
                "pool_home",
                False,
                f"AXIOM_HOME belongs to worker pool '{claimed}', not '{pool}': each pool "
                "needs its own AXIOM_HOME",
            )
        )
    else:
        out.append(Check("pool_home", True, f"claimed by pool '{pool}'"))
    return out


def run_checks(
    settings: Settings, job_root: cgroups.JobRoot | None, *, create_marker: bool = False
) -> list[Check]:
    if not LINUX:
        return [Check("linux", False, "production runners need Linux (Landlock, seccomp)")]
    checks: list[Check] = []
    euid = _os.geteuid()
    checks.append(Check("user", euid != 0, f"runs as uid {euid}" + (" (root)" if not euid else "")))
    caps = _status_field("CapEff")
    no_caps = caps is not None and int(caps, 16) == 0
    checks.append(Check("capabilities", no_caps, f"effective capabilities {caps or 'unknown'}"))
    bad_groups = sorted(set(_groups()) & set(PRIVILEGED_GROUPS))
    checks.append(
        Check(
            "groups",
            not bad_groups,
            "no host-control groups" if not bad_groups else f"member of {', '.join(bad_groups)}",
        )
    )
    reachable = [
        s
        for s in (*PRIVILEGED_SOCKETS, *_user_sockets())
        if os.path.exists(s) and os.access(s, os.R_OK | os.W_OK)
    ]
    checks.append(
        Check(
            "host_sockets",
            not reachable,
            "no container or VM socket is accessible"
            if not reachable
            else f"can open {', '.join(reachable)}",
        )
    )
    nnp = _status_field("NoNewPrivs")
    checks.append(
        Check(
            "no_new_privileges",
            nnp == "1",
            "set for the runner" if nnp == "1" else "not set (systemd NoNewPrivileges=yes)",
            warning=True,
        )
    )
    checks += check_home(settings.home, settings.worker_pool, create_marker=create_marker)
    abi = sandbox.landlock_abi()
    checks.append(
        Check("landlock", abi >= sandbox.MIN_ABI, f"Landlock ABI {abi} (needs {sandbox.MIN_ABI})")
    )
    if settings.job_network == "host":
        checks.append(
            Check(
                "job_network",
                True,
                "AXIOM_JOB_NETWORK=host: the host firewall must restrict the pool user's "
                "traffic (not verified here)",
                warning=True,
            )
        )
    else:
        checks.append(
            Check(
                "job_network",
                abi >= 4,
                f"Landlock ABI {abi}: TCP port rules "
                + ("enforced" if abi >= 4 else "need kernel 6.7+ (or AXIOM_JOB_NETWORK=host)"),
            )
        )
    arch = seccomp.current_arch()
    checks.append(
        Check(
            "seccomp",
            arch is not None,
            f"filter for {arch.name}" if arch else "no filter for this architecture",
        )
    )
    checks += _cgroup_checks(settings, job_root)
    return checks


def _cgroup_checks(settings: Settings, job_root: cgroups.JobRoot | None) -> list[Check]:
    if job_root is None:
        return [Check("cgroup", False, "no delegated cgroup v2 for job limits")]
    missing = [c for c in cgroups.LIMIT_CONTROLLERS if c not in job_root.controllers]
    out = [
        Check(
            "cgroup",
            not missing,
            f"job cgroups under {job_root.path} with "
            + ", ".join(sorted(job_root.controllers))
            + (f"; missing {', '.join(missing)}" if missing else ""),
        )
    ]
    limits = cgroups.service_limits(job_root)
    slots = max(1, settings.max_concurrent_jobs)
    need_memory = slots * settings.job_memory_mb * MiB + RUNNER_HEADROOM
    memory = limits["memory.max"]
    out.append(
        Check(
            "service_memory",
            memory is not None and memory >= need_memory,
            (
                "no MemoryMax above the job cgroups"
                if memory is None
                else f"MemoryMax {memory // MiB} MiB"
            )
            + f"; {slots} slot(s) x {settings.job_memory_mb} MiB + runner need "
            f"{need_memory // MiB} MiB",
        )
    )
    tasks = limits["pids.max"]
    need_tasks = slots * settings.job_max_tasks + TASK_HEADROOM
    out.append(
        Check(
            "service_tasks",
            tasks is not None and tasks >= need_tasks,
            ("no TasksMax above the job cgroups" if tasks is None else f"TasksMax {tasks}")
            + f"; {slots} slot(s) x {settings.job_max_tasks} tasks + runner need {need_tasks}",
        )
    )
    return out


def failures(checks: list[Check]) -> list[Check]:
    return [c for c in checks if not c.ok and not c.warning]


def report(checks: list[Check]) -> dict[str, Any]:
    return {
        "ok": not failures(checks),
        "checks": [asdict(c) for c in checks],
    }
