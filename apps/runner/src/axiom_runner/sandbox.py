"""OS sandbox for job processes (P8.3).

Applied inside each spawned job process, after its storage connections are set up and
before any job code runs. What it does depends on the operating system, and the job's
``resource_usage`` records what was actually applied:

* **Linux with Landlock** (kernel 5.19 or later; https://docs.kernel.org/userspace-api/landlock.html)
  - Files: read-only access to the Python runtime and system libraries; read-write access
    only to the job's own staging directory and the shared blob cache (plus the metadata
    database files in local SQLite mode); read access to the model signing key. Everything
    else (other users' files, the API service token, other pools' data directories, the
    operator's home directory) cannot be opened.
  - Programs: no program can be started (no execute right anywhere).
  - Network (Landlock ABI 4, kernel 6.7+): no TCP listening; outgoing TCP only to the
    configured database and object store ports. UDP (DNS) is not covered by Landlock.
  - Signals and abstract sockets (ABI 6, kernel 6.12+): the job cannot signal or connect to
    processes outside its sandbox (such as the runner).
  - ``no_new_privs`` is set, so set-uid programs cannot raise privileges.
* **Windows**: the job's Job Object forbids creating child processes (see
  :mod:`axiom_runner.isolation`). Files and network are **not** restricted.
* **Elsewhere**: nothing.

The sandbox limits what a compromised job can reach on this host. It is not a boundary
between projects served by the same runner: all of them share the database credentials
and the blob cache. Separate worker pools (separate runner processes, ideally separate OS
users or hosts) are that boundary.
"""

from __future__ import annotations

import ctypes
import os
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from axiom_runner.isolation import LINUX, WINDOWS

# Syscall numbers are the same on every Linux architecture (asm-generic, since 5.13).
_SYS_CREATE_RULESET, _SYS_ADD_RULE, _SYS_RESTRICT_SELF = 444, 445, 446
_CREATE_RULESET_VERSION = 1
_RULE_PATH_BENEATH, _RULE_NET_PORT = 1, 2
_PR_SET_NO_NEW_PRIVS = 38

# Filesystem access rights (linux/landlock.h).
EXECUTE = 1 << 0
WRITE_FILE = 1 << 1
READ_FILE = 1 << 2
READ_DIR = 1 << 3
REMOVE_DIR = 1 << 4
REMOVE_FILE = 1 << 5
MAKE_CHAR = 1 << 6
MAKE_DIR = 1 << 7
MAKE_REG = 1 << 8
MAKE_SOCK = 1 << 9
MAKE_FIFO = 1 << 10
MAKE_BLOCK = 1 << 11
MAKE_SYM = 1 << 12
REFER = 1 << 13  # ABI 2
TRUNCATE = 1 << 14  # ABI 3
IOCTL_DEV = 1 << 15  # ABI 5
_FILE_ONLY = EXECUTE | WRITE_FILE | READ_FILE | TRUNCATE | IOCTL_DEV
NET_BIND_TCP, NET_CONNECT_TCP = 1 << 0, 1 << 1  # ABI 4
SCOPE_ABSTRACT_UNIX_SOCKET, SCOPE_SIGNAL = 1 << 0, 1 << 1  # ABI 6

READ = READ_FILE | READ_DIR
WRITE = READ | WRITE_FILE | REMOVE_DIR | REMOVE_FILE | MAKE_DIR | MAKE_REG | REFER | TRUNCATE
MIN_ABI = 2  # REFER: moving staged files into the blob store needs ABI 2
_O_PATH: int = getattr(os, "O_PATH", 0) | getattr(os, "O_CLOEXEC", 0)  # Linux only


class SandboxError(RuntimeError):
    pass


@dataclass(frozen=True)
class Policy:
    read: tuple[str, ...] = ()  # files or directories, read-only
    write: tuple[str, ...] = ()  # directories, read-write
    write_files: tuple[str, ...] = ()  # single files, read-write
    tcp_ports: tuple[int, ...] = ()  # allowed outgoing TCP ports
    dropped: tuple[str, ...] = field(default=())  # read paths refused (contain the data home)


class _RulesetAttr(ctypes.Structure):
    _fields_ = [
        ("handled_access_fs", ctypes.c_uint64),
        ("handled_access_net", ctypes.c_uint64),
        ("scoped", ctypes.c_uint64),
    ]


class _PathBeneathAttr(ctypes.Structure):
    _pack_ = 1
    _fields_ = [("allowed_access", ctypes.c_uint64), ("parent_fd", ctypes.c_int32)]


class _NetPortAttr(ctypes.Structure):
    _fields_ = [("allowed_access", ctypes.c_uint64), ("port", ctypes.c_uint64)]


def _libc() -> Any:
    libc = ctypes.CDLL(None, use_errno=True)
    libc.syscall.restype = ctypes.c_long
    return libc


def landlock_abi() -> int:
    """The kernel's Landlock ABI version, or 0 where Landlock is unavailable."""
    if not LINUX:
        return 0
    try:
        abi = int(
            _libc().syscall(_SYS_CREATE_RULESET, None, ctypes.c_size_t(0), _CREATE_RULESET_VERSION)
        )
    except (OSError, AttributeError):
        return 0
    return max(abi, 0)


def capability() -> str:
    """What this computer can enforce: "full" (Linux Landlock), "processes" (Windows) or
    "none"."""
    if LINUX:
        return "full" if landlock_abi() >= MIN_ABI else "none"
    return "processes" if WINDOWS else "none"


def _port(url: str, default: int) -> int:
    try:
        return urlsplit(url).port or default
    except ValueError:
        return default


def policy_for(
    *,
    home: Path,
    staging: Path,
    database_url: str | None,
    database_ca_file: str | None,
    s3_bucket: str,
    s3_endpoint: str,
    s3_ca_file: str | None,
    s3_keys: bool,
    extra_ports: tuple[int, ...] = (),
    extra_read: tuple[str, ...] = (),
) -> Policy:
    """The paths and ports a job needs, and nothing else. ``extra_ports``/``extra_read``
    are a connector job's source port and CA file (P8.4)."""
    home = home.resolve()
    runtime = {sys.prefix, sys.base_prefix, sys.exec_prefix, sys.base_exec_prefix}
    runtime |= {p for p in sys.path if p and os.path.isabs(p)}
    system = [
        "/usr",
        "/lib",
        "/lib32",
        "/lib64",
        "/etc",
        "/proc/self",
        "/proc/thread-self",
        "/proc/meminfo",
        "/proc/cpuinfo",
        "/proc/stat",
        "/sys/fs/cgroup",
        "/sys/devices/system/cpu",
        "/dev/urandom",
    ]
    read: list[str] = []
    dropped: list[str] = []
    for raw in (*sorted(runtime), *system, database_ca_file, s3_ca_file, *extra_read):
        if not raw or not os.path.exists(raw):
            continue
        path = Path(raw).resolve()
        # Never grant a directory that contains the data home: it would expose other jobs'
        # staging, secrets and (for a shared parent) other pools' data.
        if path.is_dir() and home.is_relative_to(path):
            dropped.append(str(path))
            continue
        read.append(str(path))
    key = home / "secrets" / "model_signing_key"
    if key.is_file():
        read.append(str(key))
    write_files = ["/dev/null"]
    if database_url is None:  # local mode: the job writes the SQLite metadata database
        db = home / "metadata.sqlite"
        write_files += [
            str(p)
            for p in (db, db.with_name(db.name + "-wal"), db.with_name(db.name + "-shm"))
            if p.is_file()
        ]
    ports: set[int] = set()
    if database_url:
        ports.add(_port(database_url, 5432))
    if s3_bucket:
        if s3_endpoint:
            ports.add(_port(s3_endpoint, 443 if s3_endpoint.startswith("https") else 80))
        else:
            ports.add(443)
        if not s3_keys:
            ports.add(80)  # instance metadata service for role credentials
    ports |= {p for p in extra_ports if 0 < p < 65536}
    return Policy(
        read=tuple(dict.fromkeys(read)),
        write=(str(staging.resolve()), str((home / "blobs").resolve())),
        write_files=tuple(write_files),
        tcp_ports=tuple(sorted(ports)),
        dropped=tuple(dropped),
    )


def apply(policy: Policy) -> dict[str, Any]:
    """Restrict this process (irreversible). Returns a report of what was applied."""
    if WINDOWS:
        # The parent assigned the Job Object with an active-process limit of one.
        return {
            "mechanism": "windows job object",
            "child_processes": "denied",
            "filesystem": "not restricted (Windows)",
            "network": "not restricted (Windows)",
        }
    if not LINUX:
        raise SandboxError(f"no sandbox on {sys.platform}")
    abi = landlock_abi()
    if abi < MIN_ABI:
        raise SandboxError(
            "Landlock is unavailable"
            if abi == 0
            else f"Landlock ABI {abi} is too old (needs {MIN_ABI})"
        )
    libc = _libc()
    fs_mask = (1 << 13) - 1 | REFER
    if abi >= 3:
        fs_mask |= TRUNCATE
    if abi >= 5:
        fs_mask |= IOCTL_DEV
    attr = _RulesetAttr(handled_access_fs=fs_mask)
    size = 8
    if abi >= 4:
        attr.handled_access_net = NET_BIND_TCP | NET_CONNECT_TCP
        size = 16
    if abi >= 6:
        attr.scoped = SCOPE_ABSTRACT_UNIX_SOCKET | SCOPE_SIGNAL
        size = 24
    ruleset = int(libc.syscall(_SYS_CREATE_RULESET, ctypes.byref(attr), ctypes.c_size_t(size), 0))
    if ruleset < 0:
        raise SandboxError(f"landlock_create_ruleset failed: {os.strerror(ctypes.get_errno())}")
    try:
        for paths, access in (
            (policy.read, READ),
            (policy.write, WRITE),
            (policy.write_files, READ_FILE | WRITE_FILE | TRUNCATE | IOCTL_DEV),
        ):
            for path in paths:
                _add_path(libc, ruleset, path, access & fs_mask)
        if abi >= 4:
            for port in policy.tcp_ports:
                rule = _NetPortAttr(allowed_access=NET_CONNECT_TCP, port=port)
                if libc.syscall(_SYS_ADD_RULE, ruleset, _RULE_NET_PORT, ctypes.byref(rule), 0) < 0:
                    raise SandboxError(
                        f"landlock_add_rule(port) failed: {os.strerror(ctypes.get_errno())}"
                    )
        if libc.prctl(_PR_SET_NO_NEW_PRIVS, 1, 0, 0, 0) != 0:
            raise SandboxError("prctl(PR_SET_NO_NEW_PRIVS) failed")
        if libc.syscall(_SYS_RESTRICT_SELF, ruleset, 0) < 0:
            raise SandboxError(f"landlock_restrict_self failed: {os.strerror(ctypes.get_errno())}")
    finally:
        os.close(ruleset)
    return {
        "mechanism": f"landlock (ABI {abi})",
        "filesystem": "restricted to the runtime, the job's staging and the blob cache",
        "child_processes": "no program can be started",
        "network": (
            f"outgoing TCP only to ports {list(policy.tcp_ports)}; no listening; UDP not covered"
            if abi >= 4
            else "not restricted (Landlock ABI below 4)"
        ),
        "signals": "scoped to the sandbox" if abi >= 6 else "not scoped (Landlock ABI below 6)",
    }


def _add_path(libc: Any, ruleset: int, path: str, access: int) -> None:
    try:
        fd = os.open(path, _O_PATH)
    except FileNotFoundError:
        return
    try:
        if not os.path.isdir(path):
            access &= _FILE_ONLY
        rule = _PathBeneathAttr(allowed_access=access, parent_fd=fd)
        if libc.syscall(_SYS_ADD_RULE, ruleset, _RULE_PATH_BENEATH, ctypes.byref(rule), 0) < 0:
            raise SandboxError(
                f"landlock_add_rule({path}) failed: {os.strerror(ctypes.get_errno())}"
            )
    finally:
        os.close(fd)
