"""Per-job memory limits with Linux cgroup v2 (ADR-018).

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


@dataclass(frozen=True)
class JobRoot:
    path: Path  # absolute directory under the cgroup2 mount
    mount: Path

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
        _enable_memory(root)
        return JobRoot(root, mount)
    rel = own_cgroup(proc_self)
    if rel is None:
        raise CgroupError("this process is not in a cgroup v2 hierarchy")
    here = mount / rel.lstrip("/")
    if here.name == RUNNER_LEAF:  # already moved by an earlier Runner in this process
        root = here.parent
        _check_dir(root, "the runner's delegated cgroup")
        _enable_memory(root)
        return JobRoot(root, mount)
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
    _enable_memory(here)
    return JobRoot(here, mount)


class JobCgroup:
    """The cgroup of one job process. Create, assign the child, read accounting, remove."""

    def __init__(self, root: JobRoot, job_id: str, limit_bytes: int) -> None:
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
        except OSError as exc:
            _remove(self.path)
            raise CgroupError(
                f"cannot set the memory limit of {self.path} ({exc.strerror})"
            ) from exc

    def assign(self, pid: int) -> None:
        _write(self.path / "cgroup.procs", str(pid))

    def peak_memory(self) -> int | None:
        with contextlib.suppress(OSError, ValueError):
            return int(_read(self.path / "memory.peak"))
        return None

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
