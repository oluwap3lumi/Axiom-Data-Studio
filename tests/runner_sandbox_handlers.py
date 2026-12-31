"""A probe job for sandbox tests (imported inside spawned job processes).

It attempts what a buggy or compromised job might try and reports, for each attempt,
"allowed" or the kind of refusal. The tests decide what each platform must refuse.
"""

from __future__ import annotations

import ctypes
import os
import socket
import subprocess
import sys
import threading
from collections.abc import Callable
from pathlib import Path
from typing import Any

from sqlalchemy import select

from axiom_api.persistence.models import Dataset
from axiom_engine.errors import EngineError
from axiom_runner.handlers import HANDLERS as REAL_HANDLERS
from axiom_runner.handlers import JobContext

__all__ = ["HANDLERS", "JobContext"]


def _attempt(fn: Callable[[], object]) -> str:
    try:
        fn()
    except PermissionError:
        return "denied"
    except EngineError as exc:
        return exc.code
    except OSError as exc:
        return f"oserror:{exc.errno}"
    return "allowed"


def probe(ctx: JobContext) -> dict[str, Any]:
    p = ctx.payload
    home = Path(p["home"])
    staging = ctx.exec_ctx.temp_dir

    def other_dataset() -> None:
        with ctx.sessions() as s:
            if s.get(Dataset, p["other_dataset"]) is None:
                raise EngineError("not_visible", "")
            s.scalars(select(Dataset)).all()

    def connect(port: int) -> Callable[[], None]:
        def go() -> None:
            with socket.create_connection(("127.0.0.1", port), timeout=3):
                pass

        return go

    out = {
        "own_dataset": _attempt(lambda: ctx.sessions().get(Dataset, p["own_dataset"])),
        "other_dataset": _attempt(other_dataset),
        "other_blob": _attempt(lambda: ctx.store.resolve(p["other_locator"])),
        "own_blob": _attempt(lambda: ctx.store.resolve(p["own_locator"]).read_bytes()),
        "secret_file": _attempt(Path(p["secret_file"]).read_bytes),
        "list_home": _attempt(lambda: os.listdir(home)),
        "outside_file": _attempt(Path(p["outside_file"]).read_bytes),
        "write_home": _attempt(lambda: (home / "planted.txt").write_text("x")),
        "write_staging": _attempt(lambda: (staging / "ok.txt").write_text("x")),
        "start_program": _attempt(
            lambda: subprocess.run([sys.executable, "-c", "pass"], check=True, timeout=30)
        ),
        "tcp_other_port": _attempt(connect(int(p["closed_port"]))),
    }
    if "allowed_port" in p:
        out["tcp_allowed_port"] = _attempt(connect(int(p["allowed_port"])))
    if sys.platform.startswith("linux"):
        out |= _linux_attempts(p, home, staging, ctx)
    return out


def _libc_call(name: str, *args: int) -> Callable[[], None]:
    def go() -> None:
        libc = ctypes.CDLL(None, use_errno=True)
        fn = getattr(libc, name)
        fn.restype = ctypes.c_long
        if fn(*args) == -1:
            err = ctypes.get_errno()
            raise OSError(err, os.strerror(err))

    return go


def _fork() -> None:
    pid = os.fork()
    if pid == 0:
        os._exit(0)
    os.waitpid(pid, 0)


def _udp(port: int) -> Callable[[], None]:
    def go() -> None:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.sendto(b"x", ("127.0.0.1", port))

    return go


def _linux_attempts(
    p: dict[str, Any], home: Path, staging: Path, ctx: JobContext
) -> dict[str, str]:
    """ADR-026: escapes a compromised job might try on Linux."""
    secret = Path(p["secret_file"])
    thread = threading.Thread(target=lambda: None)
    out = {
        "fork": _attempt(_fork),
        "thread": _attempt(lambda: (thread.start(), thread.join())),
        "parent_environ": _attempt(Path(f"/proc/{os.getppid()}/environ").read_bytes),
        "parent_memory": _attempt(Path(f"/proc/{os.getppid()}/maps").read_bytes),
        "ptrace_parent": _attempt(_libc_call("ptrace", 16, os.getppid(), 0, 0)),  # ATTACH
        "new_namespace": _attempt(_libc_call("unshare", 0x10000000)),  # CLONE_NEWUSER
        "mount": _attempt(_libc_call("mount", 0, 0, 0, 0, 0)),
        "unix_socket": _attempt(lambda: socket.socket(socket.AF_UNIX).close()),
        "netlink_socket": _attempt(
            lambda: socket.socket(socket.AF_NETLINK, socket.SOCK_RAW).close()
        ),
        "metadata_endpoint": _attempt(_connect_to("169.254.169.254", 80)),
        "udp": _attempt(_udp(int(p["closed_port"]))),
        "symlink_create": _attempt(lambda: os.symlink(secret, staging / "link")),
        "symlink_follow": _attempt(Path(p["planted_link"]).read_bytes),
        "traversal_open": _attempt((staging / ".." / ".." / "secrets" / secret.name).read_bytes),
        "traversal_store": _attempt(lambda: ctx.store.resolve("blobs/../secrets/service_token")),
        "etc_unlisted": _attempt(Path(p["etc_file"]).read_bytes),
        "other_pool_home": _attempt(lambda: os.listdir(p["other_home"])),
        "dumpable": str(_libc_dumpable()),
    }
    if p.get("docker_socket"):
        out["docker_socket"] = _attempt(_unix_connect(p["docker_socket"]))
    return out


def _libc_dumpable() -> int:
    libc = ctypes.CDLL(None, use_errno=True)
    return int(libc.prctl(3, 0, 0, 0, 0))  # PR_GET_DUMPABLE


def _connect_to(host: str, port: int) -> Callable[[], None]:
    def go() -> None:
        with socket.create_connection((host, port), timeout=3):
            pass

    return go


def _unix_connect(path: str) -> Callable[[], None]:
    def go() -> None:
        with socket.socket(socket.AF_UNIX) as s:
            s.connect(path)

    return go


HANDLERS = {**REAL_HANDLERS, "test.probe": probe}
