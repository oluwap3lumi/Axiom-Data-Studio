"""seccomp-bpf system call filter for job processes (ADR-026).

Landlock (:mod:`axiom_runner.sandbox`) restricts files, TCP ports and signals. It does not
restrict creating processes (``fork``), kernel interfaces, other processes' memory or socket
families. This filter closes those gaps for the job process and every thread it starts:

* **No new processes.** ``fork``/``vfork`` fail, and ``clone`` works only for threads
  (``CLONE_THREAD``) and never with namespace flags. ``clone3`` reports ``ENOSYS`` because
  its flags sit in memory that seccomp cannot read; the C library then falls back to
  ``clone`` for threads. A fork bomb therefore cannot start; thread counts are limited by
  the job cgroup's ``pids.max`` (:mod:`axiom_runner.cgroups`).
* **No program execution** (``execve``/``execveat``), in addition to Landlock.
* **No access to other processes** (``ptrace``, ``process_vm_readv/writev``,
  ``pidfd_getfd``).
* **No kernel administration or attack surface**: mounts and the new mount API,
  ``chroot``/``pivot_root``, namespaces (``unshare``/``setns``), ``bpf``,
  ``perf_event_open``, kernel keyrings, modules, ``kexec``, ``reboot``, swap, quotas, clock
  changes, ``acct``, ``userfaultfd``, ``io_uring``, file handles (``open_by_handle_at``),
  ``fanotify``, ``personality`` and x86 port I/O.
* **Sockets**: only IPv4 and IPv6 (and Unix sockets when the database is reached through a
  Unix socket). Netlink, packet, VSOCK and every other family fail, as does
  ``socketpair``. Destination addresses cannot be checked by seccomp: outgoing TCP ports are
  restricted by Landlock, and addresses (including UDP and cloud metadata endpoints) by the
  host firewall (``docs/deployment/runner.md``).

Denied calls fail with ``EPERM`` (``ENOSYS`` for ``clone3``); they do not kill the process,
so a library that probes a call gets an ordinary error. System calls of another ABI (x32 on
x86_64, or a foreign architecture) are refused. Supported architectures: x86_64 and
aarch64; elsewhere :func:`apply` raises and a required sandbox fails closed.

The filter is installed with ``SECCOMP_FILTER_FLAG_TSYNC`` so it applies to every thread of
the process, including threads that already exist. Syscall numbers were checked against
the kernel's ``asm/unistd_64.h`` (x86_64) and ``asm-generic/unistd.h`` (aarch64).
"""

from __future__ import annotations

import ctypes
import os
import platform
import struct
from dataclasses import dataclass
from typing import Any

# seccomp_data layout: int nr; u32 arch; u64 instruction_pointer; u64 args[6]
_OFF_NR, _OFF_ARCH, _OFF_ARG0 = 0, 4, 16

# Classic BPF opcodes
_LD_W_ABS = 0x20  # BPF_LD | BPF_W | BPF_ABS
_JEQ_K = 0x15  # BPF_JMP | BPF_JEQ | BPF_K
_JGE_K = 0x35  # BPF_JMP | BPF_JGE | BPF_K
_JSET_K = 0x45  # BPF_JMP | BPF_JSET | BPF_K
_RET_K = 0x06  # BPF_RET | BPF_K

RET_ALLOW = 0x7FFF0000
RET_ERRNO = 0x00050000
RET_KILL_PROCESS = 0x80000000

_SECCOMP_SET_MODE_FILTER = 1
_SECCOMP_FILTER_FLAG_TSYNC = 1
_PR_SET_NO_NEW_PRIVS = 38
_X32_SYSCALL_BIT = 0x40000000

CLONE_THREAD = 0x00010000
CLONE_NAMESPACES = (
    0x00020000  # CLONE_NEWNS
    | 0x02000000  # CLONE_NEWCGROUP
    | 0x04000000  # CLONE_NEWUTS
    | 0x08000000  # CLONE_NEWIPC
    | 0x10000000  # CLONE_NEWUSER
    | 0x20000000  # CLONE_NEWPID
    | 0x40000000  # CLONE_NEWNET
)
AF_UNIX, AF_INET, AF_INET6 = 1, 2, 10
# Linux errno values (the filter runs only on Linux; Python's errno differs on Windows).
EPERM, ENOSYS, EAFNOSUPPORT = 1, 38, 97


class SeccompError(RuntimeError):
    pass


@dataclass(frozen=True)
class Arch:
    name: str
    audit: int  # AUDIT_ARCH_*
    numbers: dict[str, int]
    x32: bool = False  # refuse syscalls with the x32 bit set


# Calls refused with EPERM. Names missing from an architecture's table do not exist there.
DENIED = (
    "fork",
    "vfork",
    "execve",
    "execveat",
    "ptrace",
    "process_vm_readv",
    "process_vm_writev",
    "pidfd_getfd",
    "mount",
    "umount2",
    "pivot_root",
    "chroot",
    "unshare",
    "setns",
    "open_tree",
    "move_mount",
    "fsopen",
    "fsconfig",
    "fsmount",
    "fspick",
    "mount_setattr",
    "bpf",
    "perf_event_open",
    "keyctl",
    "add_key",
    "request_key",
    "kexec_load",
    "kexec_file_load",
    "init_module",
    "finit_module",
    "delete_module",
    "reboot",
    "swapon",
    "swapoff",
    "quotactl",
    "acct",
    "settimeofday",
    "clock_settime",
    "userfaultfd",
    "io_uring_setup",
    "io_uring_enter",
    "io_uring_register",
    "open_by_handle_at",
    "name_to_handle_at",
    "fanotify_init",
    "lookup_dcookie",
    "personality",
    "iopl",
    "ioperm",
    "socketpair",
)

_COMMON = {
    "io_uring_setup": 425,
    "io_uring_enter": 426,
    "io_uring_register": 427,
    "open_tree": 428,
    "move_mount": 429,
    "fsopen": 430,
    "fsconfig": 431,
    "fsmount": 432,
    "fspick": 433,
    "clone3": 435,
    "pidfd_getfd": 438,
    "mount_setattr": 442,
}

X86_64 = Arch(
    "x86_64",
    0xC000003E,
    _COMMON
    | {
        "socket": 41,
        "socketpair": 53,
        "clone": 56,
        "fork": 57,
        "vfork": 58,
        "execve": 59,
        "ptrace": 101,
        "personality": 135,
        "pivot_root": 155,
        "chroot": 161,
        "acct": 163,
        "settimeofday": 164,
        "mount": 165,
        "umount2": 166,
        "swapon": 167,
        "swapoff": 168,
        "reboot": 169,
        "iopl": 172,
        "ioperm": 173,
        "init_module": 175,
        "delete_module": 176,
        "quotactl": 179,
        "lookup_dcookie": 212,
        "clock_settime": 227,
        "kexec_load": 246,
        "add_key": 248,
        "request_key": 249,
        "keyctl": 250,
        "unshare": 272,
        "perf_event_open": 298,
        "fanotify_init": 300,
        "name_to_handle_at": 303,
        "open_by_handle_at": 304,
        "setns": 308,
        "process_vm_readv": 310,
        "process_vm_writev": 311,
        "finit_module": 313,
        "kexec_file_load": 320,
        "bpf": 321,
        "execveat": 322,
        "userfaultfd": 323,
    },
    x32=True,
)

AARCH64 = Arch(
    "aarch64",
    0xC00000B7,
    _COMMON
    | {
        "lookup_dcookie": 18,
        "umount2": 39,
        "mount": 40,
        "pivot_root": 41,
        "chroot": 51,
        "quotactl": 60,
        "acct": 89,
        "personality": 92,
        "unshare": 97,
        "kexec_load": 104,
        "init_module": 105,
        "delete_module": 106,
        "clock_settime": 112,
        "ptrace": 117,
        "reboot": 142,
        "settimeofday": 170,
        "socket": 198,
        "socketpair": 199,
        "add_key": 217,
        "request_key": 218,
        "keyctl": 219,
        "clone": 220,
        "execve": 221,
        "swapon": 224,
        "swapoff": 225,
        "perf_event_open": 241,
        "fanotify_init": 262,
        "name_to_handle_at": 264,
        "open_by_handle_at": 265,
        "setns": 268,
        "process_vm_readv": 270,
        "process_vm_writev": 271,
        "finit_module": 273,
        "bpf": 280,
        "execveat": 281,
        "userfaultfd": 282,
        "kexec_file_load": 294,
    },
)

ARCHES = {"x86_64": X86_64, "amd64": X86_64, "aarch64": AARCH64, "arm64": AARCH64}


def current_arch() -> Arch | None:
    return ARCHES.get(platform.machine().lower())


def _stmt(code: int, k: int) -> tuple[int, int, int, int]:
    return (code, 0, 0, k)


def _jump(code: int, k: int, jt: int, jf: int) -> tuple[int, int, int, int]:
    if not (0 <= jt <= 255 and 0 <= jf <= 255):
        raise SeccompError("filter too large for a BPF jump")
    return (code, jt, jf, k)


def build(arch: Arch, *, allow_unix: bool = False) -> list[tuple[int, int, int, int]]:
    """The BPF program as (code, jt, jf, k) tuples. Pure: unit-tested on every OS."""
    eperm = RET_ERRNO | EPERM
    prog: list[tuple[int, int, int, int]] = [
        _stmt(_LD_W_ABS, _OFF_ARCH),
        _jump(_JEQ_K, arch.audit, 1, 0),
        _stmt(_RET_K, RET_KILL_PROCESS),  # a foreign ABI: never expected, never allowed
        _stmt(_LD_W_ABS, _OFF_NR),
    ]
    if arch.x32:
        prog += [_jump(_JGE_K, _X32_SYSCALL_BIT, 0, 1), _stmt(_RET_K, eperm)]
    denied = sorted({arch.numbers[n] for n in DENIED if n in arch.numbers})
    clone3, clone, socket = (arch.numbers[n] for n in ("clone3", "clone", "socket"))
    # Layout after the denied comparisons (offsets from the end of that block):
    base = len(prog) + len(denied)
    deny_at = base + 5  # shared "return EPERM"
    clone_at = base + 6  # clone flag checks
    socket_at = base + 11  # socket family checks

    def to(at: int, here: int) -> int:
        return at - here - 1

    for nr in denied:
        prog.append(_jump(_JEQ_K, nr, to(deny_at, len(prog)), 0))
    prog += [
        _jump(_JEQ_K, clone3, 0, 1),  # base + 0
        _stmt(_RET_K, RET_ERRNO | ENOSYS),  # base + 1
        _jump(_JEQ_K, clone, to(clone_at, base + 2), 0),  # base + 2
        _jump(_JEQ_K, socket, to(socket_at, base + 3), 0),  # base + 3
        _stmt(_RET_K, RET_ALLOW),  # base + 4
        _stmt(_RET_K, eperm),  # base + 5: deny_at
        # clone: a thread, never a process or namespace
        _stmt(_LD_W_ABS, _OFF_ARG0),  # base + 6: clone_at
        _jump(_JSET_K, CLONE_THREAD, 0, 2),  # not a thread -> base + 10
        _jump(_JSET_K, CLONE_NAMESPACES, 1, 0),  # namespace flag -> base + 10
        _stmt(_RET_K, RET_ALLOW),  # base + 9
        _stmt(_RET_K, eperm),  # base + 10
        # socket: IPv4, IPv6 and optionally Unix
        _stmt(_LD_W_ABS, _OFF_ARG0),  # base + 11: socket_at
        _jump(_JEQ_K, AF_INET, 2, 0),  # -> base + 15
        _jump(_JEQ_K, AF_INET6, 1, 0),  # -> base + 15
        _jump(_JEQ_K, AF_UNIX, 0 if allow_unix else 1, 1),
        _stmt(_RET_K, RET_ALLOW),  # base + 15
        _stmt(_RET_K, RET_ERRNO | EAFNOSUPPORT),  # base + 16
    ]
    if prog[deny_at] != (_RET_K, 0, 0, eperm) or prog[clone_at][3] != _OFF_ARG0:
        raise SeccompError("BPF layout mismatch")
    for i, (code, jt, jf, _k) in enumerate(prog):
        if code in (_JEQ_K, _JGE_K, _JSET_K) and i + 1 + max(jt, jf) >= len(prog):
            raise SeccompError("BPF jump outside the program")
    return prog


def evaluate(prog: list[tuple[int, int, int, int]], nr: int, arch_audit: int, arg0: int = 0) -> int:
    """Run the program on one system call (pure interpreter, for tests)."""
    data = struct.pack("<iIQ6Q", nr, arch_audit, 0, arg0 & 0xFFFFFFFFFFFFFFFF, 0, 0, 0, 0, 0)
    acc, pc = 0, 0
    while True:
        code, jt, jf, k = prog[pc]
        if code == _LD_W_ABS:
            acc = struct.unpack_from("<I", data, k)[0]
            pc += 1
        elif code == _RET_K:
            return k
        else:
            taken = {
                _JEQ_K: acc == k,
                _JGE_K: acc >= k,
                _JSET_K: (acc & k) != 0,
            }[code]
            pc += 1 + (jt if taken else jf)


class _SockFilter(ctypes.Structure):
    _fields_ = [
        ("code", ctypes.c_uint16),
        ("jt", ctypes.c_uint8),
        ("jf", ctypes.c_uint8),
        ("k", ctypes.c_uint32),
    ]


class _SockFprog(ctypes.Structure):
    _fields_ = [("len", ctypes.c_uint16), ("filter", ctypes.POINTER(_SockFilter))]


_SYS_SECCOMP = {"x86_64": 317, "aarch64": 277}


def apply(*, allow_unix: bool = False) -> dict[str, Any]:
    """Install the filter on every thread of this process (irreversible)."""
    arch = current_arch()
    if arch is None:
        raise SeccompError(f"no seccomp filter for architecture {platform.machine()}")
    prog = build(arch, allow_unix=allow_unix)
    libc = ctypes.CDLL(None, use_errno=True)
    libc.syscall.restype = ctypes.c_long
    if libc.prctl(_PR_SET_NO_NEW_PRIVS, 1, 0, 0, 0) != 0:
        raise SeccompError("prctl(PR_SET_NO_NEW_PRIVS) failed")
    filters = (_SockFilter * len(prog))(*(_SockFilter(*ins) for ins in prog))
    fprog = _SockFprog(len(prog), filters)
    rc = libc.syscall(
        _SYS_SECCOMP[arch.name],
        _SECCOMP_SET_MODE_FILTER,
        _SECCOMP_FILTER_FLAG_TSYNC,
        ctypes.byref(fprog),
    )
    if rc != 0:
        err = ctypes.get_errno()
        detail = os.strerror(err) if rc < 0 else f"thread {rc} could not be synchronised"
        raise SeccompError(f"seccomp(SET_MODE_FILTER) failed: {detail}")
    return {
        "mechanism": f"seccomp-bpf ({arch.name}, all threads)",
        "processes": "fork, vfork and non-thread clone refused",
        "denied_calls": len({n for n in DENIED if n in arch.numbers}),
        "socket_families": "IPv4, IPv6" + (", Unix" if allow_unix else ""),
    }
