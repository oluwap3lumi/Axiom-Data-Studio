"""Handlers used only by isolation tests (imported inside spawned job processes)."""

from __future__ import annotations

import os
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
    time.sleep(float(ctx.payload.get("seconds", 600)))  # never checks cancellation
    return {"finished": True}


def allocate(ctx: JobContext) -> dict[str, Any]:
    blob = bytearray(int(ctx.payload["mb"]) * 1024 * 1024)
    blob[-1] = 1
    return {"allocated_mb": len(blob) // (1024 * 1024)}


def crash(ctx: JobContext) -> dict[str, Any]:
    os._exit(3)


HANDLERS = {
    "test.ok": ok,
    "test.sleep": cooperative_sleep,
    "test.hang": ignore_cancel,
    "test.alloc": allocate,
    "test.crash": crash,
}
