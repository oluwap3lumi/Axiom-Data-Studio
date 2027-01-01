"""Entry point of an isolated job process (spawned by the runner).

Two one-way pipes: ``control`` (parent -> child: "cancel") and ``results`` (child -> parent:
one final message). The child applies POSIX limits first (on Windows the parent assigns
it to a Job Object), executes the handler with cooperative cancellation, and reports its
outcome. If it is killed (timeout, memory, forced cancel) the parent records that instead.
Database writes made by handlers are atomic per transaction; a kill mid-transaction rolls
back, and blobs committed without metadata are reported (never deleted) by maintenance.

P8.3: the child connects to storage, then applies the OS sandbox (``axiom_runner.sandbox``)
before any job code runs, and hands the handler sessions and a store limited to the job's
project (``axiom_api.persistence.scope``). It never loads the API service token.

ADR-026: the sandbox is applied while the process has a single thread (Landlock restricts
only the calling thread), so the cancellation listener starts afterwards; a cancel sent
earlier waits in the pipe. Files are limited to the job's disk budget (``RLIMIT_FSIZE``).
"""

from __future__ import annotations

import contextlib
import importlib
import logging
import os
import tempfile
import threading
import time
from dataclasses import dataclass, field
from multiprocessing.connection import Connection
from pathlib import Path
from typing import Any

from sqlalchemy import Connection as DbConnection

from axiom_api import observability
from axiom_api.persistence.db import engine_for, make_session_factory
from axiom_api.persistence.scope import ProjectScopedStore, scoped_sessions
from axiom_api.settings import Settings
from axiom_engine.errors import EngineError, OperationCancelledError
from axiom_engine.execution.context import ExecutionContext, ResourceLimits
from axiom_runner import cgroups, sandbox
from axiom_runner.isolation import LINUX, apply_child_limits, self_peak_memory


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
    trace_id: str | None = None  # ADR-027: for the job's log lines
    # Connector jobs (P8.4): the decrypted connection secret and the source's TCP port.
    secret: str | None = field(default=None, repr=False)
    extra_ports: tuple[int, ...] = ()
    # ADR-018: the job's cgroup (as /proc/self/cgroup shows it) when one enforces the budget.
    cgroup: str | None = None


_OOM_MARKERS = ("failed to map segment", "cannot allocate memory", "out of memory")
_EFBIG = 27  # Linux: a write beyond RLIMIT_FSIZE (Python ignores SIGXFSZ)
_DISK_ERROR: tuple[str, str, dict[str, Any]] = (
    "disk_limit_exceeded",
    "The job wrote a file larger than its disk limit.",
    {},
)


def _is_file_too_large(exc: BaseException) -> bool:
    seen: set[int] = set()
    cur: BaseException | None = exc
    while cur is not None and id(cur) not in seen:
        seen.add(id(cur))
        if isinstance(cur, OSError) and cur.errno == _EFBIG:
            return True
        cur = cur.__cause__ or cur.__context__
    return False


def _limit_file_size(limit_bytes: int) -> None:
    if not LINUX or limit_bytes <= 0:
        return
    resource: Any = importlib.import_module("resource")  # POSIX only
    _soft, hard = resource.getrlimit(resource.RLIMIT_FSIZE)
    cap = limit_bytes if hard == resource.RLIM_INFINITY else min(hard, limit_bytes)
    resource.setrlimit(resource.RLIMIT_FSIZE, (cap, cap))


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


def _storage(spec: ChildSpec) -> tuple[Any, ProjectScopedStore, DbConnection | None]:
    """Project-scoped sessions and store; in SQLite mode also a connection kept open for the
    whole job, so the database's -wal/-shm files exist when the sandbox grants them."""
    settings = spec.settings
    engine = engine_for(settings, "job")
    keeper: DbConnection | None = None
    if settings.database_url is None:
        keeper = engine.connect()
        keeper.exec_driver_sql("SELECT count(*) FROM sqlite_master")
        keeper.commit()
    remote = None
    if settings.object_store:
        from axiom_api.objectstore import S3BlobRemote  # noqa: PLC0415 - server only

        remote = S3BlobRemote(settings)
    sessions = scoped_sessions(make_session_factory(engine), spec.project_id)
    store = ProjectScopedStore(
        settings.home,
        remote,
        sessions=sessions,
        project_id=spec.project_id,
        staging_root=Path(spec.staging),
    )
    return sessions, store, keeper


def _sandbox(spec: ChildSpec) -> dict[str, Any]:
    mode = spec.settings.job_sandbox
    if mode == "off":
        return {"mode": "off"}
    s = spec.settings
    policy = sandbox.policy_for(
        home=s.home,
        staging=Path(spec.staging),
        database_url=s.database_url,
        database_ca_file=s.database_ca_file,
        s3_bucket=s.s3_bucket,
        s3_endpoint=s.s3_endpoint,
        s3_ca_file=s.s3_ca_file,
        s3_keys=s.s3_access_key_id is not None,
        extra_ports=spec.extra_ports,
        extra_read=(s.connector_ca_file,) if spec.extra_ports and s.connector_ca_file else (),
    )
    try:
        report = sandbox.apply(policy)
    except sandbox.SandboxError as exc:
        if mode == "required":
            raise EngineError(
                "sandbox_unavailable",
                "The job sandbox could not be applied, so the job was not run.",
                {"reason": str(exc)},
            ) from exc
        return {"mode": mode, "mechanism": "none", "reason": str(exc)}
    return {"mode": mode, **report}


def child_main(control: Connection, results: Connection, spec: ChildSpec) -> None:
    if spec.cgroup is not None and not cgroups.wait_until_placed(spec.cgroup):
        # Fail closed: never run job code outside the cgroup that enforces its budget.
        try:
            results.send(
                {
                    "status": "failed",
                    "error": (
                        "memory_limit_unavailable",
                        "The job's memory limit could not be applied, so it was not run.",
                        {},
                    ),
                }
            )
        finally:
            results.close()
        return
    apply_child_limits(spec.memory_limit_bytes, address_space=spec.cgroup is None)
    _limit_file_size(spec.settings.job_disk_mb * 1024 * 1024)
    # Temporary files of Python, SQLite and libraries go to the job's own staging directory.
    for name in ("TMPDIR", "TEMP", "TMP", "SQLITE_TMPDIR"):
        os.environ[name] = spec.staging
    tempfile.tempdir = spec.staging
    observability.configure_logging(spec.settings, "job")
    observability.job_id.set(spec.job_id)
    observability.run_id.set(spec.run_id)
    observability.trace_id.set(observability.valid_trace_id(spec.trace_id))
    observability.project_id.set(spec.project_id)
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

    message: dict[str, Any]
    report: dict[str, Any] = {"mode": spec.settings.job_sandbox, "mechanism": "not reached"}
    keeper: DbConnection | None = None
    try:
        handlers = importlib.import_module(spec.handlers_module)
        sessions, store, keeper = _storage(spec)
        report = _sandbox(spec)
        threading.Thread(target=listen, name="cancel-listener", daemon=True).start()
        job_context = handlers.JobContext(
            job_id=spec.job_id,
            run_id=spec.run_id,
            project_id=spec.project_id,
            payload=spec.payload,
            sessions=sessions,
            store=store,
            exec_ctx=exec_ctx,
            secret=spec.secret,
            settings=spec.settings,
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
        if _is_file_too_large(exc):
            message = {"status": "failed", "error": _DISK_ERROR}
        elif spec.memory_limit_bytes and _is_out_of_memory(exc):
            message = {
                "status": "failed",
                "error": ("memory_limit_exceeded", "The job exceeded its memory budget.", {}),
            }
        else:
            message = {
                "status": "failed",
                "error": ("internal_error", "The job failed due to an unexpected error.", {}),
            }
    if keeper is not None:
        with contextlib.suppress(Exception):
            keeper.close()
    message["sandbox"] = report
    message["child_wall_s"] = round(time.perf_counter() - started, 3)
    message["child_peak_memory_bytes"] = self_peak_memory()
    try:
        results.send(message)
    finally:
        results.close()
