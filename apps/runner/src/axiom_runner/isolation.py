"""OS-level resource enforcement for isolated job processes.

What is *hard* (enforced by the operating system) vs *advisory*:

* **Windows** — the job process is assigned to a Job Object with
  ``JOB_OBJECT_LIMIT_JOB_MEMORY`` (committed memory of the whole process tree; allocations
  beyond it fail) and ``JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE`` (if the runner dies, the OS
  terminates the job's processes). Peak memory is read from the Job Object accounting.
  Caveat: assignment happens right after the process starts, so a few milliseconds of the
  interpreter's startup run before the limit applies.
* **Linux with a delegated cgroup v2** (ADR-018, :mod:`axiom_runner.cgroups`) — each job
  process runs in its own cgroup with ``memory.max`` = the budget: the kernel limits the
  resident memory of the job's process tree and kills it when it is exceeded. Peak memory is
  ``memory.peak``. The child dies with the runner (``PR_SET_PDEATHSIG=SIGKILL``).
* **Linux without one** (fallback) — the child sets ``RLIMIT_AS`` (virtual address space;
  allocations beyond it fail). Address space exceeds resident memory, and native libraries
  reserve it per CPU core, so job processes start with capped native thread pools and malloc
  arenas (:func:`native_thread_env`); budgets still need about 1 GB of headroom. Peak memory
  is the child's own ``ru_maxrss``.
* **Elsewhere** (e.g. macOS) — limits are **advisory**: DuckDB's ``memory_limit`` is set and
  memory is monitored, but nothing is enforced by the OS.

In all cases the wall-clock timeout is enforced by the parent terminating the process.
These are resource limits, not a security sandbox; the P8.3 sandbox (file, program and
network restrictions) is in :mod:`axiom_runner.sandbox`.
"""

from __future__ import annotations

import ctypes
import importlib
import sys
from ctypes import wintypes
from dataclasses import dataclass
from typing import Any

WINDOWS = sys.platform == "win32"
# Windows-only ctypes APIs (WinDLL, get_last_error) are declared per-platform by typeshed;
# going through an untyped handle keeps this module type-checking identically everywhere.
_ct: Any = ctypes
LINUX = sys.platform.startswith("linux")


@dataclass(frozen=True)
class Enforcement:
    memory: str  # "hard: windows job object" | "hard: cgroup v2" | "hard: RLIMIT_AS" | ...
    survives_runner_death: bool


CGROUP_ENFORCEMENT = "hard: cgroup v2 memory.max (resident memory of the job's process tree)"


def enforcement(cgroup: bool = False) -> Enforcement:
    if WINDOWS:
        return Enforcement("hard: windows job object (JOB_OBJECT_LIMIT_JOB_MEMORY)", False)
    if LINUX and cgroup:
        return Enforcement(CGROUP_ENFORCEMENT, False)
    if LINUX:
        return Enforcement("hard: RLIMIT_AS (virtual address space)", False)
    return Enforcement("advisory (DuckDB memory_limit + monitoring)", True)


# Native thread pools that otherwise start one thread (and reserve memory) per CPU core.
_THREAD_VARS = (
    "OMP_NUM_THREADS",
    "OPENBLAS_NUM_THREADS",
    "MKL_NUM_THREADS",
    "BLIS_NUM_THREADS",
    "VECLIB_MAXIMUM_THREADS",
    "NUMEXPR_MAX_THREADS",
)


def native_thread_env(threads: int) -> dict[str, str]:
    """Environment for job processes: native math libraries use ``threads`` threads (the
    per-job DuckDB thread count) and glibc keeps two malloc arenas, so a job's CPU use and
    reserved address space no longer grow with the machine's core count."""
    env = {name: str(max(1, threads)) for name in _THREAD_VARS}
    env["MALLOC_ARENA_MAX"] = "2"
    return env


# --- Windows Job Objects ------------------------------------------------------------------
if WINDOWS:

    class _IoCounters(ctypes.Structure):
        _fields_ = [
            (n, ctypes.c_ulonglong)
            for n in (
                "ReadOperationCount",
                "WriteOperationCount",
                "OtherOperationCount",
                "ReadTransferCount",
                "WriteTransferCount",
                "OtherTransferCount",
            )
        ]

    class _BasicLimit(ctypes.Structure):
        _fields_ = [
            ("PerProcessUserTimeLimit", ctypes.c_int64),
            ("PerJobUserTimeLimit", ctypes.c_int64),
            ("LimitFlags", wintypes.DWORD),
            ("MinimumWorkingSetSize", ctypes.c_size_t),
            ("MaximumWorkingSetSize", ctypes.c_size_t),
            ("ActiveProcessLimit", wintypes.DWORD),
            ("Affinity", ctypes.c_size_t),
            ("PriorityClass", wintypes.DWORD),
            ("SchedulingClass", wintypes.DWORD),
        ]

    class _ExtendedLimit(ctypes.Structure):
        _fields_ = [
            ("BasicLimitInformation", _BasicLimit),
            ("IoInfo", _IoCounters),
            ("ProcessMemoryLimit", ctypes.c_size_t),
            ("JobMemoryLimit", ctypes.c_size_t),
            ("PeakProcessMemoryUsed", ctypes.c_size_t),
            ("PeakJobMemoryUsed", ctypes.c_size_t),
        ]

    _JobObjectExtendedLimitInformation = 9
    _LIMIT_ACTIVE_PROCESS = 0x00000008
    _LIMIT_JOB_MEMORY = 0x00000200
    _LIMIT_DIE_ON_UNHANDLED_EXCEPTION = 0x00000400
    _LIMIT_KILL_ON_JOB_CLOSE = 0x00002000
    _PROCESS_ACCESS = 0x0001 | 0x0100 | 0x0400  # TERMINATE | SET_QUOTA | QUERY_INFORMATION

    _k32 = _ct.WinDLL("kernel32", use_last_error=True)
    _k32.CreateJobObjectW.restype = wintypes.HANDLE
    _k32.CreateJobObjectW.argtypes = [ctypes.c_void_p, wintypes.LPCWSTR]
    _k32.SetInformationJobObject.restype = wintypes.BOOL
    _k32.SetInformationJobObject.argtypes = [
        wintypes.HANDLE,
        ctypes.c_int,
        ctypes.c_void_p,
        wintypes.DWORD,
    ]
    _k32.QueryInformationJobObject.restype = wintypes.BOOL
    _k32.QueryInformationJobObject.argtypes = [
        wintypes.HANDLE,
        ctypes.c_int,
        ctypes.c_void_p,
        wintypes.DWORD,
        ctypes.c_void_p,
    ]
    _k32.OpenProcess.restype = wintypes.HANDLE
    _k32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    _k32.AssignProcessToJobObject.restype = wintypes.BOOL
    _k32.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
    _k32.TerminateJobObject.restype = wintypes.BOOL
    _k32.TerminateJobObject.argtypes = [wintypes.HANDLE, wintypes.UINT]
    _k32.CloseHandle.restype = wintypes.BOOL
    _k32.CloseHandle.argtypes = [wintypes.HANDLE]


class JobObject:
    """A Windows Job Object owning one job process tree."""

    def __init__(self, memory_limit_bytes: int, *, single_process: bool = False) -> None:
        """``single_process``: the job may not create child processes (P8.3 sandbox)."""
        if not WINDOWS:
            raise RuntimeError("Job Objects are Windows-only")
        handle = _k32.CreateJobObjectW(None, None)
        if not handle:
            raise OSError(_ct.get_last_error(), "CreateJobObjectW failed")
        self.handle = handle
        info = _ExtendedLimit()
        info.BasicLimitInformation.LimitFlags = (
            _LIMIT_JOB_MEMORY | _LIMIT_KILL_ON_JOB_CLOSE | _LIMIT_DIE_ON_UNHANDLED_EXCEPTION
        )
        info.JobMemoryLimit = memory_limit_bytes
        if single_process:
            info.BasicLimitInformation.LimitFlags |= _LIMIT_ACTIVE_PROCESS
            info.BasicLimitInformation.ActiveProcessLimit = 1
        if not _k32.SetInformationJobObject(
            handle, _JobObjectExtendedLimitInformation, ctypes.byref(info), ctypes.sizeof(info)
        ):
            err = _ct.get_last_error()
            _k32.CloseHandle(handle)
            raise OSError(err, "SetInformationJobObject failed")

    def assign(self, pid: int) -> None:
        proc = _k32.OpenProcess(_PROCESS_ACCESS, False, pid)
        if not proc:
            raise OSError(_ct.get_last_error(), "OpenProcess failed")
        try:
            if not _k32.AssignProcessToJobObject(self.handle, proc):
                raise OSError(_ct.get_last_error(), "AssignProcessToJobObject failed")
        finally:
            _k32.CloseHandle(proc)

    def peak_memory(self) -> int | None:
        info = _ExtendedLimit()
        ok = _k32.QueryInformationJobObject(
            self.handle,
            _JobObjectExtendedLimitInformation,
            ctypes.byref(info),
            ctypes.sizeof(info),
            None,
        )
        return int(info.PeakJobMemoryUsed) if ok else None

    def terminate(self, exit_code: int = 137) -> None:
        _k32.TerminateJobObject(self.handle, exit_code)

    def close(self) -> None:
        if self.handle:
            _k32.CloseHandle(self.handle)
            self.handle = None


# --- Linux / POSIX (called inside the child before any work) --------------------------------
def _posix_resource() -> Any:
    # Loaded dynamically: the module does not exist on Windows, and a platform-narrowed
    # import would make one branch "unreachable" for the type checker on each OS.
    return importlib.import_module("resource")


def apply_child_limits(memory_limit_bytes: int, *, address_space: bool = True) -> None:
    """``address_space=False`` when a cgroup enforces the budget (``RLIMIT_AS`` would only
    reject jobs for address space they reserve but never use)."""
    if not LINUX:
        return  # Windows: the parent assigns a Job Object; other OSes: advisory only
    if address_space:
        res = _posix_resource()
        res.setrlimit(res.RLIMIT_AS, (memory_limit_bytes, memory_limit_bytes))
    try:
        libc = ctypes.CDLL("libc.so.6", use_errno=True)
        libc.prctl(1, 9)  # PR_SET_PDEATHSIG = 1, SIGKILL = 9
    except OSError:
        pass  # best effort; the parent still kills on timeout/cancel


def self_peak_memory() -> int | None:
    """This process's peak resident memory in bytes (POSIX), or None."""
    if WINDOWS:
        return None
    rss = _posix_resource().getrusage(_posix_resource().RUSAGE_SELF).ru_maxrss
    return int(rss if sys.platform == "darwin" else rss * 1024)
