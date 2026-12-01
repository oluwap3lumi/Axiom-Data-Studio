"""Single local runner: recover stale jobs, claim, heartbeat, execute, finalize.

One heavy job at a time (Build.md §3.2). Cancellation is cooperative: the heartbeat thread
observes ``cancel_requested`` and interrupts the engine; the job is only recorded as
``cancelled`` once the handler has actually stopped.
"""

from __future__ import annotations

import logging
import os
import socket
import threading
import uuid
from collections.abc import Mapping

from axiom_api import jobs as jobq
from axiom_api.persistence.db import session_scope
from axiom_api.services.maintenance import cleanup_stale_staging, find_orphan_blobs
from axiom_api.state import AppState
from axiom_engine.environment import environment_fingerprint, environment_hash
from axiom_engine.errors import EngineError, OperationCancelledError
from axiom_engine.execution.context import ExecutionContext
from axiom_runner.handlers import HANDLERS, Handler, JobContext

log = logging.getLogger("axiom.runner")


class Runner:
    def __init__(self, state: AppState, handlers: Mapping[str, Handler] | None = None) -> None:
        self.state = state
        self.handlers = dict(handlers or HANDLERS)
        self.owner = f"{socket.gethostname()[:24]}:{os.getpid()}:{uuid.uuid4().hex[:8]}"
        self.stop_event = threading.Event()

    def recover(self) -> list[str]:
        with session_scope(self.state.sessions) as s:
            ids = jobq.recover_stale(s)
        if ids:
            log.warning("marked %d stale job(s) as interrupted", len(ids))
        return ids

    def run_once(self) -> str | None:
        """Claim and execute at most one job. Returns the job id, if any."""
        settings = self.state.settings
        with session_scope(self.state.sessions) as s:
            job = jobq.claim_next(
                s,
                owner=self.owner,
                lease_seconds=settings.job_lease_seconds,
                kinds=list(self.handlers),
            )
            if job is None:
                return None
            job_id, run_id, project_id = job.id, job.run_id, job.project_id
            kind, payload = job.kind, dict(job.payload)
        log.info("claimed job=%s kind=%s", job_id, kind)
        staging = self.state.store.new_staging_dir()
        exec_ctx = ExecutionContext(staging, self.state.limits)
        done = threading.Event()
        lease_lost = threading.Event()

        def beat() -> None:
            while not done.wait(settings.job_heartbeat_seconds):
                with session_scope(self.state.sessions) as hs:
                    cancel = jobq.heartbeat(
                        hs,
                        job_id=job_id,
                        owner=self.owner,
                        lease_seconds=settings.job_lease_seconds,
                    )
                if cancel is None:
                    lease_lost.set()
                    exec_ctx.cancel()
                    return
                if cancel:
                    exec_ctx.cancel()

        heart = threading.Thread(target=beat, name=f"heartbeat-{job_id[:8]}", daemon=True)
        heart.start()
        env = environment_fingerprint()
        state = jobq.JobState.FAILED
        result = None
        code: str | None = None
        message: str | None = None
        details: dict[str, object] | None = None
        try:
            ctx = JobContext(
                job_id=job_id,
                run_id=run_id,
                project_id=project_id,
                payload=payload,
                sessions=self.state.sessions,
                store=self.state.store,
                exec_ctx=exec_ctx,
            )
            result = self.handlers[kind](ctx)
            state = jobq.JobState.SUCCEEDED
        except OperationCancelledError:
            state = jobq.JobState.CANCELLED
            code, message = "cancelled", "The job was cancelled."
        except EngineError as exc:
            code, message, details = exc.code, exc.message, exc.details
        except Exception:  # job boundary: record a safe error, never a traceback
            log.exception("job=%s failed unexpectedly", job_id)
            code, message = "internal_error", "The job failed due to an unexpected error."
        finally:
            done.set()
            heart.join(timeout=5)
            self.state.store.remove_staging_dir(staging)
        if lease_lost.is_set():
            log.error("job=%s lost its lease; result discarded", job_id)
            return job_id
        with session_scope(self.state.sessions) as s:
            jobq.finish(
                s,
                job_id=job_id,
                owner=self.owner,
                state=state,
                result=result,
                error_code=code,
                error_message=message,
                error_details=details,
                environment=env,
                environment_hash=environment_hash(env),
            )
        log.info("finished job=%s state=%s", job_id, state)
        return job_id

    def maintenance(self) -> None:
        """Startup housekeeping: remove stale scratch dirs; report (never delete) orphans."""
        removed = cleanup_stale_staging(self.state.store)
        if removed:
            log.info("removed %d stale staging director(ies)", removed)
        with session_scope(self.state.sessions) as s:
            report = find_orphan_blobs(s, self.state.store)
        if report.orphan_count:
            log.warning(
                "%d unreferenced blob(s) (%d bytes) found; not deleted (requires approval)",
                report.orphan_count,
                report.orphan_bytes,
            )

    def serve(self) -> None:
        self.recover()
        self.maintenance()
        log.info("runner %s started", self.owner)
        while not self.stop_event.is_set():
            try:
                worked = self.run_once()
            except Exception:
                log.exception("runner loop error")
                worked = None
            if worked is None:
                self.recover()
                self.stop_event.wait(self.state.settings.runner_poll_seconds)
        log.info("runner %s stopped", self.owner)
