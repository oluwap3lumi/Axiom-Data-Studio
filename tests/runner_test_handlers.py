"""Handlers used only by isolation tests (imported inside spawned job processes)."""

from __future__ import annotations

import os
import threading
import time
from pathlib import Path
from typing import Any

from axiom_runner.handlers import JobContext

__all__ = ["HANDLERS", "JobContext"]


def ok(ctx: JobContext) -> dict[str, Any]:
    return {"pid": os.getpid(), "echo": ctx.payload.get("echo")}


def cooperative_sleep(ctx: JobContext) -> dict[str, Any]:
    if marker := ctx.payload.get("started_marker"):
        Path(marker).write_text("started", encoding="utf-8")  # lets tests cancel mid-handler
    deadline = time.monotonic() + float(ctx.payload.get("seconds", 30))
    while time.monotonic() < deadline:
        ctx.exec_ctx.check_cancelled()
        time.sleep(0.05)
    return {"slept": True}


def ignore_cancel(ctx: JobContext) -> dict[str, Any]:
    (ctx.exec_ctx.temp_dir / "pid").write_text(str(os.getpid()), encoding="ascii")
    time.sleep(float(ctx.payload.get("seconds", 600)))  # never checks cancellation
    return {"finished": True}


def allocate(ctx: JobContext) -> dict[str, Any]:
    blob = bytearray(int(ctx.payload["mb"]) * 1024 * 1024)
    blob[-1] = 1
    return {"allocated_mb": len(blob) // (1024 * 1024)}


def crash(ctx: JobContext) -> dict[str, Any]:
    os._exit(3)


def fill_disk(ctx: JobContext) -> dict[str, Any]:
    """ADR-026: write ``files`` files of ``mb`` MiB into staging, then wait to be stopped."""
    chunk = b"\0" * (1024 * 1024)
    written = 0
    for i in range(int(ctx.payload.get("files", 1))):
        with open(ctx.exec_ctx.temp_dir / f"fill-{i}.bin", "wb") as f:
            for _ in range(int(ctx.payload["mb"])):
                f.write(chunk)
                written += 1
    time.sleep(float(ctx.payload.get("wait", 30)))
    return {"written_mb": written}


def spin(ctx: JobContext) -> dict[str, Any]:
    deadline = time.monotonic() + float(ctx.payload.get("seconds", 2))
    n = 0
    while time.monotonic() < deadline:
        n += 1
    return {"loops": n}


def thread_bomb(ctx: JobContext) -> dict[str, Any]:
    """ADR-026: start threads until refused (or ``limit``); report how many started."""
    stop = threading.Event()
    started, error = 0, None
    threads = []
    try:
        for _ in range(int(ctx.payload.get("limit", 300))):
            t = threading.Thread(target=stop.wait, daemon=True)
            t.start()
            threads.append(t)
            started += 1
    except RuntimeError as exc:  # "can't start new thread"
        error = str(exc)[:80]
    finally:
        stop.set()
        for t in threads:
            t.join(5)
    return {"started": started, "error": error}


def fork_bomb(ctx: JobContext) -> dict[str, Any]:
    """ADR-026: try to fork repeatedly; children exit at once."""
    forked, errors = 0, []
    for _ in range(int(ctx.payload.get("attempts", 50))):
        try:
            pid = os.fork()  # type: ignore[attr-defined,unused-ignore]
        except OSError as exc:
            errors.append(exc.errno)
            continue
        if pid == 0:
            os._exit(0)
        forked += 1
        os.waitpid(pid, 0)
    return {"forked": forked, "errors": sorted(set(errors))}


HANDLERS = {
    "test.ok": ok,
    "test.sleep": cooperative_sleep,
    "test.hang": ignore_cancel,
    "test.alloc": allocate,
    "test.crash": crash,
    "test.fill": fill_disk,
    "test.spin": spin,
    "test.threads": thread_bomb,
    "test.forkbomb": fork_bomb,
}
