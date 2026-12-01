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
    except Exception:  # job boundary: safe error only, details stay in the local log
        log.exception("job %s failed unexpectedly", spec.job_id)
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
