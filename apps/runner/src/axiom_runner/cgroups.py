"""Per-job memory, process-count and CPU limits with Linux cgroup v2 (ADR-018, ADR-026).

Each job process is placed in its own cgroup whose ``memory.max`` is the job's budget. The
kernel then limits the *resident* memory (and page cache) of the job's whole process tree,
which is what the budget means. ``RLIMIT_AS``, the fallback, limits *reserved address space*
instead; native libraries reserve address space in proportion to the number of CPU cores, so
on many-core machines it rejected jobs that used a fraction of their budget.

Where job cgroups are created (the "job root"):

* ``AXIOM_JOB_CGROUP_ROOT`` — an existing cgroup directory the runner's user may write, with
  no processes in it. The runner's own cgroup and the job root must share an ancestor whose
  ``cgroup.procs`` the runner may write (cgroup v2 delegation containment).
* otherwise, the runner's own cgroup if it is delegated (systemd ``Delegate=yes``) and the
  runner is its only process: the runner moves itself into the leaf ``axiom-runner`` and
  creates job cgroups beside it (cgroup v2 allows controllers only on cgroups without
  processes of their own).

ADR-026 adds, when the delegated cgroup offers the controllers: ``pids.max`` (threads and
processes of the job together: a thread bomb stops at the limit; new processes are refused
by the seccomp filter anyway) and ``cpu.max`` (the job's CPU share). ``AXIOM_JOB_CGROUP=
required`` needs all three controllers. Job cgroups left behind by a runner that died are
killed and removed when the next runner starts (:func:`sweep`).

Only the runner (parent) writes to cgroup files; job processes only read
``/proc/self/cgroup`` to confirm they were placed before doing any work.
"""

from __future__ import annotations

import contextlib
import os
import re
import signal
import time
from dataclasses import dataclass
from pathlib import Path

CGROUP_MOUNT = Path("/sys/fs/cgroup")
RUNNER_LEAF = "axiom-runner"
JOB_PREFIX = "axiom-job-"
# signal.SIGKILL does not exist on Windows; this module only acts on Linux.
_SIGKILL: int = getattr(signal, "SIGKILL", 9)
_JOB_NAME = re.compile(r"^axiom-job-[0-9a-f-]{8,36}$")


class CgroupError(Exception):
    """Job cgroups cannot be used here; the message says why (safe to log)."""


LIMIT_CONTROLLERS = ("memory", "pids", "cpu")
CPU_PERIOD_US = 100_000


@dataclass(frozen=True)
class JobRoot:
    path: Path  # absolute directory under the cgroup2 mount
    mount: Path
    controllers: frozenset[str] = frozenset({"memory"})  # enabled for job cgroups

    def relative(self, child: Path) -> str:
        return "/" + child.relative_to(self.mount).as_posix()


def _read(path: Path) -> str:
    return path.read_text(encoding="ascii").strip()


def _write(path: Path, value: str) -> None:
    # One write() per value: cgroup files take each write as one command.
    fd = os.open(path, os.O_WRONLY)
    try:
        os.write(fd, value.encode("ascii"))
    finally:
        os.close(fd)


def own_cgroup(proc_self: Path = Path("/proc/self/cgroup")) -> str | None:
    """This process's cgroup v2 path (``0::/...`` line), or None on cgroup v1 / not Linux."""
    try:
        lines = proc_self.read_text(encoding="ascii").splitlines()
    except OSError:
        return None
    for line in lines:
        if line.startswith("0::"):
            return line[3:] or "/"
    return None


def _controllers(path: Path) -> set[str]:
    return set(_read(path / "cgroup.controllers").split())


def _procs(path: Path) -> list[int]:
    return [int(p) for p in _read(path / "cgroup.procs").split()]


def _enable_memory(path: Path) -> None:
    if "memory" not in _read(path / "cgroup.subtree_control").split():
        try:
            _write(path / "cgroup.subtree_control", "+memory")
        except OSError as exc:
            raise CgroupError(
                f"cannot enable the memory controller below {path} ({exc.strerror})"
            ) from exc


def _enable_limits(path: Path) -> frozenset[str]:
    """Enable memory (mandatory) and pids/cpu (when offered) for the job cgroups below."""
    _enable_memory(path)
    enabled = {"memory"}
    offered = _controllers(path)
    for name in ("pids", "cpu"):
        if name not in offered:
            continue
        if name not in _read(path / "cgroup.subtree_control").split():
            try:
                _write(path / "cgroup.subtree_control", f"+{name}")
            except OSError:
                continue
        enabled.add(name)
    return frozenset(enabled)


def _check_dir(path: Path, what: str) -> None:
    if not (path / "cgroup.controllers").is_file():
        raise CgroupError(f"{what} {path} is not a cgroup v2 directory")
    if "memory" not in _controllers(path):
        raise CgroupError(f"the memory controller is not available in {what} {path}")
    for name in ("cgroup.subtree_control", "cgroup.procs"):
        if not os.access(path / name, os.W_OK):
            raise CgroupError(f"{what} {path} is not delegated to this user ({name})")
    if not os.access(path, os.W_OK):
        raise CgroupError(f"{what} {path} is not delegated to this user (cannot create)")


def inspect(
    configured: str | None,
    *,
    mount: Path = CGROUP_MOUNT,
    proc_self: Path = Path("/proc/self/cgroup"),
) -> JobRoot:
    """Read-only :func:`prepare` for ``axiom-runner --check``: where job cgroups would go and
    which limit controllers that cgroup offers. Moves no process and enables nothing."""
    if not (mount / "cgroup.controllers").is_file():
        raise CgroupError(f"no cgroup v2 hierarchy at {mount}")
    if configured:
        root = Path(configured)
        if not root.is_absolute() or ".." in root.parts:
            raise CgroupError("AXIOM_JOB_CGROUP_ROOT must be an absolute path")
    else:
        rel = own_cgroup(proc_self)
        if rel is None:
            raise CgroupError("this process is not in a cgroup v2 hierarchy")
        root = mount / rel.lstrip("/")
        if root.name == RUNNER_LEAF:
            root = root.parent
        if root == mount:
            raise CgroupError("the runner is in the root cgroup, which is never delegated")
    _check_dir(root, "the job cgroup root")
    offered = _controllers(root) & set(LIMIT_CONTROLLERS)
    return JobRoot(root, mount, frozenset(offered))


def prepare(
    configured: str | None,
    *,
    mount: Path = CGROUP_MOUNT,
    proc_self: Path = Path("/proc/self/cgroup"),
    pid: int | None = None,
) -> JobRoot:
    """Find (and set up) the cgroup under which job cgroups are created. Idempotent."""
    if not (mount / "cgroup.controllers").is_file():
        raise CgroupError(f"no cgroup v2 hierarchy at {mount}")
    me = pid if pid is not None else os.getpid()
    if configured:
        root = Path(configured)
        if not root.is_absolute() or ".." in root.parts:
            raise CgroupError("AXIOM_JOB_CGROUP_ROOT must be an absolute path")
        try:
            root.resolve().relative_to(mount.resolve())
        except ValueError as exc:
            raise CgroupError(f"AXIOM_JOB_CGROUP_ROOT must be under {mount}") from exc
        _check_dir(root, "AXIOM_JOB_CGROUP_ROOT")
        if _procs(root):
            raise CgroupError(f"AXIOM_JOB_CGROUP_ROOT {root} must not contain processes")
        return JobRoot(root, mount, _enable_limits(root))
    rel = own_cgroup(proc_self)
    if rel is None:
        raise CgroupError("this process is not in a cgroup v2 hierarchy")
    here = mount / rel.lstrip("/")
    if here.name == RUNNER_LEAF:  # already moved by an earlier Runner in this process
        root = here.parent
        _check_dir(root, "the runner's delegated cgroup")
        return JobRoot(root, mount, _enable_limits(root))
    if here == mount:
        raise CgroupError("the runner is in the root cgroup, which is never delegated")
    _check_dir(here, "the runner's cgroup")
    others = [p for p in _procs(here) if p != me]
    if others:
        raise CgroupError(
            f"the runner's cgroup {here} has other processes; run the runner as its own "
            "systemd service with Delegate=yes, or set AXIOM_JOB_CGROUP_ROOT"
        )
    leaf = here / RUNNER_LEAF
    leaf.mkdir(exist_ok=True)
    try:
        _write(leaf / "cgroup.procs", str(me))
    except OSError as exc:
        raise CgroupError(f"cannot move the runner into {leaf} ({exc.strerror})") from exc
    return JobRoot(here, mount, _enable_limits(here))


def sweep(root: JobRoot) -> int:
    """Kill and remove job cgroups left by a runner that died (ADR-026). Returns how many.

    Only directories named like job cgroups are touched; the runner's own leaf is not."""
    removed = 0
    try:
        children = [p for p in root.path.iterdir() if p.is_dir() and _JOB_NAME.match(p.name)]
    except OSError:
        return 0
    for path in children:
        if (path / "cgroup.kill").exists():
            with contextlib.suppress(OSError):
                _write(path / "cgroup.kill", "1")
        else:
            with contextlib.suppress(OSError, ValueError):
                for pid in _procs(path):
                    with contextlib.suppress(ProcessLookupError, PermissionError):
                        os.kill(pid, _SIGKILL)
        _remove(path)
        removed += 0 if path.exists() else 1
    return removed


def service_limits(root: JobRoot) -> dict[str, int | None]:
    """The tightest memory.max and pids.max set on the job root or its ancestors below the
    mount (the systemd service's MemoryMax/TasksMax), or None where there is none."""
    found: dict[str, int | None] = {"memory.max": None, "pids.max": None}
    path = root.path
    while path != root.mount and root.mount in path.parents:
        for name, current in list(found.items()):
            with contextlib.suppress(OSError, ValueError):
                raw = _read(path / name)
                if raw != "max":
                    value = int(raw)
                    found[name] = value if current is None else min(current, value)
        path = path.parent
    return found


class JobCgroup:
    """The cgroup of one job process. Create, assign the child, read accounting, remove."""

    def __init__(
        self,
        root: JobRoot,
        job_id: str,
        limit_bytes: int,
        *,
        max_tasks: int | None = None,
        cpus: float | None = None,
    ) -> None:
        name = f"{JOB_PREFIX}{job_id}"
        if not _JOB_NAME.match(name):
            raise CgroupError("invalid job id for a cgroup name")
        self.path = root.path / name
        self.relative = root.relative(self.path)
        try:
            self.path.mkdir()
        except FileExistsError:  # left over by a runner that died; it has no processes now
            _remove(self.path)
            self.path.mkdir()
        except OSError as exc:
            raise CgroupError(f"cannot create {self.path} ({exc.strerror})") from exc
        try:
            _write(self.path / "memory.max", str(limit_bytes))
            if (self.path / "memory.swap.max").exists():
                _write(self.path / "memory.swap.max", "0")  # the budget is real memory
            if (self.path / "memory.oom.group").exists():
                _write(self.path / "memory.oom.group", "1")  # an OOM kill stops the whole job
            self.limits: dict[str, str] = {"memory.max": str(limit_bytes)}
            if max_tasks and "pids" in root.controllers:
                _write(self.path / "pids.max", str(max_tasks))
                self.limits["pids.max"] = str(max_tasks)
            if cpus and "cpu" in root.controllers:
                value = f"{max(1000, int(cpus * CPU_PERIOD_US))} {CPU_PERIOD_US}"
                _write(self.path / "cpu.max", value)
                self.limits["cpu.max"] = value
        except OSError as exc:
            _remove(self.path)
            raise CgroupError(f"cannot set the limits of {self.path} ({exc.strerror})") from exc

    def assign(self, pid: int) -> None:
        _write(self.path / "cgroup.procs", str(pid))

    def peak_memory(self) -> int | None:
        with contextlib.suppress(OSError, ValueError):
            return int(_read(self.path / "memory.peak"))
        return None

    def accounting(self) -> dict[str, int]:
        """CPU time, throttling and task counts (where the kernel provides them)."""
        out: dict[str, int] = {}
        with contextlib.suppress(OSError, ValueError):
            for line in _read(self.path / "cpu.stat").splitlines():
                key, _, value = line.partition(" ")
                if key in ("usage_usec", "nr_throttled", "throttled_usec"):
                    out[f"cpu_{key}"] = int(value)
        with contextlib.suppress(OSError, ValueError):
            out["tasks_peak"] = int(_read(self.path / "pids.peak"))
        with contextlib.suppress(OSError, ValueError):
            for line in _read(self.path / "pids.events").splitlines():
                key, _, value = line.partition(" ")
                if key == "max":
                    out["tasks_refused"] = int(value)
        return out

    def oom_killed(self) -> bool:
        with contextlib.suppress(OSError, ValueError):
            for line in _read(self.path / "memory.events").splitlines():
                key, _, value = line.partition(" ")
                if key in ("oom_kill", "oom_group_kill") and int(value) > 0:
                    return True
        return False

    def kill(self) -> None:
        """Kill every process of the job (the child and anything it started)."""
        if (self.path / "cgroup.kill").exists():
            with contextlib.suppress(OSError):
                _write(self.path / "cgroup.kill", "1")
                return
        with contextlib.suppress(OSError, ValueError):
            for p in _procs(self.path):
                with contextlib.suppress(ProcessLookupError):
                    os.kill(p, _SIGKILL)

    def close(self) -> None:
        _remove(self.path)


def _remove(path: Path, attempts: int = 50) -> None:
    """Remove an (emptying) cgroup directory; processes may take a moment to be reaped."""
    for _ in range(attempts):
        try:
            path.rmdir()
            return
        except FileNotFoundError:
            return
        except OSError:
            time.sleep(0.1)


def wait_until_placed(expected: str, timeout_s: float = 10.0) -> bool:
    """In the job process: wait until the runner has moved us into our cgroup."""
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        if own_cgroup() == expected:
            return True
        time.sleep(0.01)
    return own_cgroup() == expected
