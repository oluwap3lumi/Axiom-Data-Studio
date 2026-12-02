"""Entry point of an isolated job process (spawned by the runner).

Two one-way pipes: ``control`` (parent -> child: "cancel") and ``results`` (child -> parent:
one final message). The child applies POSIX limits first (on Windows the parent assigns
it to a Job Object), executes the handler with cooperative cancellation, and reports its
outcome. If it is killed (timeout, memory, forced cancel) the parent records that instead.
Database writes made by handlers are atomic per transaction; a kill mid-transaction rolls
back, and blobs committed without metadata are reported (never deleted) by maintenance.
"""

from __future__ import annotations

import importlib
import logging
import threading
import time
from dataclasses import dataclass
from multiprocessing.connection import Connection
from pathlib import Path
from typing import Any

from axiom_api.settings import Settings
from axiom_api.state import AppState
from axiom_engine.errors import EngineError, OperationCancelledError
from axiom_engine.execution.context import ExecutionContext, ResourceLimits
from axiom_runner.isolation import apply_child_limits, self_peak_memory


@dataclass(frozen=True)
class ChildSpec:
    job_id: str
    run_id: str
    project_id: str
    kind: str
    payload: dict[str, Any]
    staging: str
    settings: Settings
    memory_limit_bytes: int
    duckdb_memory_limit: str
    handlers_module: str


_OOM_MARKERS = ("failed to map segment", "cannot allocate memory", "out of memory")


def _is_out_of_memory(exc: BaseException) -> bool:
    """Allocation failures that do not surface as MemoryError under an address-space limit
    (e.g. the dynamic loader failing to map a shared library: ImportError/OSError ENOMEM)."""
    seen: set[int] = set()
    cur: BaseException | None = exc
    while cur is not None and id(cur) not in seen:
        seen.add(id(cur))
        if isinstance(cur, MemoryError) or (isinstance(cur, OSError) and cur.errno == 12):
            return True
        if any(m in str(cur).lower() for m in _OOM_MARKERS):
            return True
        cur = cur.__cause__ or cur.__context__
    return False


def child_main(control: Connection, results: Connection, spec: ChildSpec) -> None:
    apply_child_limits(spec.memory_limit_bytes)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    log = logging.getLogger("axiom.runner.child")
    started = time.perf_counter()
    exec_ctx = ExecutionContext(
        Path(spec.staging),
        ResourceLimits(threads=spec.settings.duckdb_threads, memory_limit=spec.duckdb_memory_limit),
    )

    def listen() -> None:
        try:
            while True:
                if control.recv() == "cancel":
                    exec_ctx.cancel()
        except (EOFError, OSError):
            return

    threading.Thread(target=listen, name="cancel-listener", daemon=True).start()
    message: dict[str, Any]
    try:
        handlers = importlib.import_module(spec.handlers_module)
        state = AppState.build(spec.settings, migrate=False)
        job_context = handlers.JobContext(
            job_id=spec.job_id,
            run_id=spec.run_id,
            project_id=spec.project_id,
            payload=spec.payload,
            sessions=state.sessions,
            store=state.store,
            exec_ctx=exec_ctx,
        )
        result = handlers.HANDLERS[spec.kind](job_context)
        message = {"status": "succeeded", "result": result}
    except OperationCancelledError:
        message = {"status": "cancelled"}
    except EngineError as exc:
        message = {"status": "failed", "error": (exc.code, exc.message, exc.details)}
    except MemoryError:
        message = {
            "status": "failed",
            "error": ("memory_limit_exceeded", "The job exceeded its memory budget.", {}),
        }
    except Exception as exc:  # job boundary: safe error only, details stay in the local log
        log.exception("job %s failed unexpectedly", spec.job_id)
        if spec.memory_limit_bytes and _is_out_of_memory(exc):
            message = {
                "status": "failed",
                "error": ("memory_limit_exceeded", "The job exceeded its memory budget.", {}),
            }
        else:
            message = {
                "status": "failed",
                "error": ("internal_error", "The job failed due to an unexpected error.", {}),
            }
    message["child_wall_s"] = round(time.perf_counter() - started, 3)
    message["child_peak_memory_bytes"] = self_peak_memory()
    try:
        results.send(message)
    finally:
        results.close()
