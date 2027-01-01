"""Local runner: recover stale jobs, claim, execute (isolated or inline), finalize.

Execution modes (``AXIOM_JOB_ISOLATION``):

* ``process`` (default) — each job runs in a spawned child process. The parent owns the
  lease/heartbeat, enforces the wall-clock timeout and forced cancellation by terminating
  the process (tree), applies the OS memory budget (see :mod:`axiom_runner.isolation`),
  records resource usage and always removes the job's staging directory.
* ``inline`` — the handler runs in the runner process (used by fast unit tests). Timeout
  and cancellation are cooperative only; memory is not enforced. Recorded as such.

Pools and scope (P8.3): a runner claims only jobs of its ``worker_pool``. Every job, in
either mode, gets sessions and an artifact store limited to its project; isolated jobs also
run inside the OS sandbox of :mod:`axiom_runner.sandbox`.

Concurrency: up to ``max_concurrent_jobs`` jobs run at once (default 1, Build.md §3.2),
and at most ``max_jobs_per_project`` of them for one project across the pool (ADR-026).
A job is recorded ``cancelled`` only once its work has actually stopped (cooperatively or
because the process was terminated).

Production (server mode, ADR-026): the runner refuses to start unless the host checks of
:mod:`axiom_runner.hardening` pass, job processes get memory, task and CPU limits from their
cgroup, a staging-disk limit enforced here, and the sandbox report of every job is checked.
"""

from __future__ import annotations

import contextlib
import importlib
import logging
import multiprocessing as mp
import os
import socket
import threading
import time
import uuid
from collections.abc import Mapping
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any

from axiom_api import __version__, fleet, observability, signing, telemetry
from axiom_api import jobs as jobq
from axiom_api.persistence.db import session_scope, utcnow
from axiom_api.persistence.scope import ProjectScopedStore, scoped_sessions
from axiom_api.services.maintenance import cleanup_stale_staging, find_orphan_blobs
from axiom_api.state import AppState
from axiom_engine.environment import environment_fingerprint, environment_hash
from axiom_engine.errors import EngineError, OperationCancelledError
from axiom_engine.execution.context import ExecutionContext
from axiom_engine.storage.local import force_rmtree
from axiom_runner import cgroups, hardening, sandbox
from axiom_runner.child import ChildSpec, child_main
from axiom_runner.handlers import HANDLERS, Handler, JobContext
from axiom_runner.isolation import (
    LINUX,
    WINDOWS,
    JobObject,
    enforcement,
    native_thread_env,
    self_peak_memory,
)

log = logging.getLogger("axiom.runner")
MiB = 1024 * 1024
PROJECT_SCOPE = "sessions and artifact store limited to the job's project"


@dataclass(frozen=True)
class Claim:
    job_id: str
    run_id: str
    project_id: str
    kind: str
    payload: dict[str, Any]
    staging: Path
    secret: str | None = field(default=None, repr=False)
    extra_ports: tuple[int, ...] = ()


@dataclass
class Outcome:
    state: jobq.JobState
    result: dict[str, Any] | None = None
    code: str | None = None
    message: str | None = None
    details: dict[str, Any] | None = None
    lease_lost: bool = False
    usage: dict[str, Any] = field(default_factory=dict)


def connector_access(
    state: AppState, project_id: str, kind: str, payload: Mapping[str, Any]
) -> tuple[str | None, tuple[int, ...]]:
    """For connector jobs: the decrypted connection secret and the source's TCP port.

    Read from the job's project only (a payload naming another project's connection fails),
    and the port comes from the stored connection, never from the payload. The secret stays
    in memory: it is handed to the job, not written to its payload, result or logs."""
    if not kind.startswith("connector."):
        return None, ()
    from axiom_api import secrets_store  # noqa: PLC0415
    from axiom_api.connectors import connection_port  # noqa: PLC0415
    from axiom_api.persistence.models import Connection, ConnectorSecret, DatasetSource  # noqa: PLC0415

    sessions = scoped_sessions(state.sessions, project_id)
    with session_scope(sessions, write=False) as s:
        connection_id = payload.get("connection_id")
        if connection_id is None and payload.get("dataset_source_id") is not None:
            src = s.get(DatasetSource, str(payload["dataset_source_id"]))
            connection_id = src.connection_id if src is not None else None
        conn = s.get(Connection, str(connection_id)) if connection_id is not None else None
        if conn is None:
            raise EngineError("connection_missing", "The connection no longer exists.")
        port = connection_port(conn.config)
        if conn.secret_id is None:
            return None, (port,)
        secret_id = conn.secret_id
    # Secrets are outside the project scope on purpose (job code never reads them); the
    # runner reads this one row and checks it belongs to the job's project.
    with session_scope(state.sessions, write=False) as s:
        row = s.get(ConnectorSecret, secret_id)
        if row is None or row.project_id != project_id:
            raise EngineError("secret_missing", "The connection's secret no longer exists.")
        blob, stored_key = bytes(row.ciphertext), row.key_id
    ring = secrets_store.load_keyring(state.settings)  # current and earlier keys (ADR-025)
    return secrets_store.decrypt(ring, secret_id, project_id, blob, stored_key), (port,)


# <home>/staging-owners/<dir>: "<host> <pid>" of the runner using staging/<dir> (ADR-026).
# Outside staging/, where no job sandbox can write.
OWNERS_DIR = "staging-owners"


def _mark_staging(staging: Path) -> Path:
    """Record which runner process uses a job's staging directory (ADR-026). The record
    sits outside the directory, where the job's sandbox cannot write."""
    owners = staging.parent.parent / OWNERS_DIR
    owners.mkdir(mode=0o700, exist_ok=True)
    owner_file = owners / staging.name
    owner_file.write_text(f"{socket.gethostname()} {os.getpid()}\n", encoding="utf-8")
    return owner_file


def pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    if WINDOWS:
        import ctypes  # noqa: PLC0415

        k32: Any = getattr(ctypes, "windll").kernel32  # noqa: B009 - Windows only
        handle = k32.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
        if not handle:
            return False
        try:
            code = ctypes.c_ulong()
            k32.GetExitCodeProcess(handle, ctypes.byref(code))
            return code.value == 259  # STILL_ACTIVE
        finally:
            k32.CloseHandle(handle)
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    if LINUX:  # a zombie (exited, not yet reaped by its new parent) is not running
        with contextlib.suppress(OSError, IndexError):
            stat = Path(f"/proc/{pid}/stat").read_text(encoding="ascii", errors="replace")
            return stat.rpartition(")")[2].split()[0] not in ("Z", "X")
    return True


def cleanup_abandoned_staging(staging_root: Path) -> int:
    """Remove staging directories of jobs whose runner process on this host has died
    (killed, crashed, host power loss). Directories of live runners, of other hosts and
    without a record (API uploads) are left to the age-based cleanup."""
    owners = staging_root.parent / OWNERS_DIR
    if not owners.is_dir():
        return 0
    host = socket.gethostname()
    removed = 0
    for record in owners.iterdir():
        try:
            owner_host, _, raw_pid = record.read_text(encoding="utf-8").strip().partition(" ")
            pid = int(raw_pid)
        except (OSError, ValueError):
            continue
        if owner_host != host or pid_alive(pid):
            continue
        target = staging_root / record.name
        if target.is_symlink() or (target.exists() and not target.is_dir()):
            continue
        if force_rmtree(target):
            with contextlib.suppress(OSError):
                record.unlink()
            removed += 1
    return removed


def sandbox_held(mode: str, report: Any) -> bool:
    """Whether a job's own sandbox report satisfies ``AXIOM_JOB_SANDBOX`` (ADR-026)."""
    if mode != "required":
        return True
    if not isinstance(report, dict):
        return False
    mechanism = str(report.get("mechanism", ""))
    if LINUX:
        return mechanism.startswith("landlock") and "system_calls" in report
    return mechanism == "windows job object"


def disk_usage(path: Path) -> int:
    """Bytes allocated below ``path``; never follows symbolic links."""
    total = 0
    stack = [path]
    while stack:
        current = stack.pop()
        try:
            entries = list(os.scandir(current))
        except OSError:
            continue
        for entry in entries:
            try:
                st = entry.stat(follow_symlinks=False)
            except OSError:
                continue
            if entry.is_dir(follow_symlinks=False):
                stack.append(Path(entry.path))
            blocks = getattr(st, "st_blocks", None)
            total += blocks * 512 if blocks is not None else st.st_size
    return total


def duckdb_budget(job_memory_mb: int, configured: str) -> str:
    """DuckDB's memory target inside a job: at most 60% of the job's hard budget."""
    return f"{max(256, int(job_memory_mb * 0.6))}MiB" if job_memory_mb else configured


class Runner:
    def __init__(self, state: AppState, handlers: Mapping[str, Handler] | None = None) -> None:
        self.state = state
        self.inline_handlers = dict(handlers or HANDLERS)
        self.owner = f"{socket.gethostname()[:24]}:{os.getpid()}:{uuid.uuid4().hex[:8]}"
        self.stop_event = threading.Event()
        # ADR-027: what the registration row reports (busy slots, finished jobs by state).
        self.started_at = utcnow()
        self._busy = 0
        self._finished: dict[str, int] = {}
        self._counts_lock = threading.Lock()
        settings = state.settings
        self.isolated = settings.job_isolation == "process"
        if self.isolated:
            module = importlib.import_module(settings.runner_handlers)
            self.kinds = sorted(module.HANDLERS)
            if settings.job_sandbox == "required" and sandbox.capability() != "full":
                raise RuntimeError(
                    "AXIOM_JOB_SANDBOX=required, but this computer cannot sandbox jobs "
                    "(needs Linux with Landlock, kernel 5.19 or later)"
                )
            if settings.job_sandbox != "off":
                # Sandboxed jobs can read the model signing key but not create it.
                from axiom_engine.ml.bundle import ModelSigner  # noqa: PLC0415

                ModelSigner.for_workspace(state.store.root)
            # Spawned job processes inherit this environment (operator values win).
            for name, value in native_thread_env(settings.duckdb_threads).items():
                os.environ.setdefault(name, value)
            self.job_root, self.cgroup_reason = self._job_cgroup_root()
            if self.job_root is not None:
                left = cgroups.sweep(self.job_root)
                if left:
                    log.warning("removed %d job cgroup(s) left by an earlier runner", left)
        else:
            self.kinds = sorted(self.inline_handlers)
        if settings.server_mode and not settings.allow_unsandboxed_jobs:
            self._production_checks()

    def _production_checks(self) -> None:
        """ADR-026: never serve a multi-user deployment from an unsafe host."""
        checks = hardening.run_checks(self.state.settings, self.job_root, create_marker=True)
        for check in checks:
            if check.warning and not check.ok:
                log.warning("runner check %s: %s", check.name, check.detail)
        failed = hardening.failures(checks)
        if failed:
            raise RuntimeError(
                "the runner's host checks failed: "
                + "; ".join(f"{c.name}: {c.detail}" for c in failed)
                + " (axiom-runner --check; docs/deployment/runner.md)"
            )

    job_root: cgroups.JobRoot | None = None
    cgroup_reason: str | None = None

    def _job_cgroup_root(self) -> tuple[cgroups.JobRoot | None, str | None]:
        """ADR-018: where per-job memory cgroups go, or why there are none (fail closed
        when AXIOM_JOB_CGROUP=required)."""
        settings = self.state.settings
        if settings.job_cgroup == "off":
            return None, "AXIOM_JOB_CGROUP=off"
        if not LINUX:
            reason = "cgroup memory limits need Linux"
        else:
            try:
                root = cgroups.prepare(settings.job_cgroup_root)
            except cgroups.CgroupError as exc:
                reason = str(exc)
            else:
                missing = [c for c in cgroups.LIMIT_CONTROLLERS if c not in root.controllers]
                if missing and settings.job_cgroup == "required":
                    raise RuntimeError(
                        "AXIOM_JOB_CGROUP=required, but the delegated cgroup lacks the "
                        f"{', '.join(missing)} controller(s) (task and CPU limits)"
                    )
                for name in missing:
                    log.warning("job cgroups have no %s controller; that limit is off", name)
                return root, None
        if settings.job_cgroup == "required":
            raise RuntimeError(
                f"AXIOM_JOB_CGROUP=required, but job cgroups are unavailable: {reason}"
            )
        if LINUX:
            log.warning("job memory falls back to RLIMIT_AS: %s", reason)
        return None, reason

    # -- lifecycle ---------------------------------------------------------------------
    def recover(self) -> list[str]:
        with session_scope(self.state.sessions) as s:
            ids = jobq.recover_stale(s)
        if ids:
            log.warning("marked %d stale job(s) as interrupted", len(ids))
        return ids

    def recover_safely(self) -> None:
        """Periodic recovery: a transient metadata error (such as a SQLite write lock held
        past the busy timeout) is logged and retried on the next tick, never fatal."""
        try:
            self.recover()
        except Exception:
            log.exception("stale-job recovery failed; retrying on the next tick")

    def maintenance(self) -> None:
        """Startup housekeeping: remove stale scratch dirs; report (never delete) orphans."""
        abandoned = cleanup_abandoned_staging(self.state.store.staging_root)
        if abandoned:
            log.warning("removed %d staging director(ies) of jobs whose runner died", abandoned)
        removed = cleanup_stale_staging(self.state.store)
        if removed:
            log.info("removed %d stale staging director(ies)", removed)
        with session_scope(self.state.sessions) as s:
            pruned = fleet.prune_runners(s)
        if pruned:
            log.info("removed %d runner registration(s) older than 24 hours", pruned)
        with session_scope(self.state.sessions) as s:
            report = find_orphan_blobs(s, self.state.store)
        if report.orphan_count:
            log.warning(
                "%d unreferenced blob(s) (%d bytes) found; not deleted (requires approval)",
                report.orphan_count,
                report.orphan_bytes,
            )

    def _heartbeat(self, job_id: str) -> bool | None:
        with session_scope(self.state.sessions) as s:
            return jobq.heartbeat(
                s,
                job_id=job_id,
                owner=self.owner,
                lease_seconds=self.state.settings.job_lease_seconds,
            )

    # -- execution ---------------------------------------------------------------------
    def run_once(self) -> str | None:
        """Claim and execute at most one job. Returns the job id, if any."""
        settings = self.state.settings
        with session_scope(self.state.sessions) as s:
            job = jobq.claim_next(
                s,
                owner=self.owner,
                lease_seconds=settings.job_lease_seconds,
                kinds=self.kinds,
                pool=settings.worker_pool,
                per_project=settings.effective_max_jobs_per_project,
            )
            if job is None:
                return None
            job_id, run_id, project_id = job.id, job.run_id, job.project_id
            kind, payload = job.kind, dict(job.payload)
            trace = observability.valid_trace_id(job.trace_id)
        with self._counts_lock:
            self._busy += 1
        try:
            with observability.job_context(job_id, run_id, trace, project_id):
                state = self._run_claimed(job_id, run_id, project_id, kind, payload)
        finally:
            with self._counts_lock:
                self._busy -= 1
        with self._counts_lock:
            self._finished[state] = self._finished.get(state, 0) + 1
        return job_id

    def _run_claimed(
        self, job_id: str, run_id: str, project_id: str, kind: str, payload: dict[str, Any]
    ) -> str:
        """Run a claimed job and record its outcome; returns the final state (or
        ``lease_lost`` when the result was discarded)."""
        log.info("claimed job=%s kind=%s", job_id, kind)
        staging = self.state.store.new_staging_dir()
        owner_file = _mark_staging(staging)
        env = environment_fingerprint()
        try:
            try:
                secret, ports = connector_access(self.state, project_id, kind, payload)
            except EngineError as exc:
                outcome = Outcome(
                    jobq.JobState.FAILED, code=exc.code, message=exc.message, details=exc.details
                )
            else:
                claim = Claim(job_id, run_id, project_id, kind, payload, staging, secret, ports)
                outcome = self._run_process(claim) if self.isolated else self._run_inline(claim)
        finally:
            self.state.store.remove_staging_dir(staging)  # temporary artifacts never linger
            with contextlib.suppress(OSError):
                owner_file.unlink()
        if outcome.lease_lost:
            log.error("job=%s lost its lease; result discarded", job_id)
            return "lease_lost"
        if outcome.state == jobq.JobState.SUCCEEDED:
            outcome = self._sign_outputs(run_id, outcome)
        with session_scope(self.state.sessions) as s:
            jobq.finish(
                s,
                job_id=job_id,
                owner=self.owner,
                state=outcome.state,
                result=outcome.result,
                error_code=outcome.code,
                error_message=outcome.message,
                error_details=outcome.details,
                environment=env,
                environment_hash=environment_hash(env),
                resource_usage=outcome.usage,
            )
        log.info(
            "finished job=%s state=%s usage=%s",
            job_id,
            outcome.state,
            outcome.usage,
            extra={"fields": {"kind": kind, "state": str(outcome.state), "error": outcome.code}},
        )
        return str(outcome.state)

    def _sign_outputs(self, run_id: str, outcome: Outcome) -> Outcome:
        """Sign the run's signable artifacts here, in the runner: job processes never hold the
        signing key. A signing failure fails the job rather than leaving unsigned output that
        is expected to be signed."""
        try:
            with session_scope(self.state.sessions) as s:
                signing.sign_run_artifacts(s, self.state.settings, self.state.store, run_id)
        except EngineError as exc:
            log.error("signing failed for run=%s: %s", run_id, exc.code)
            return Outcome(
                jobq.JobState.FAILED,
                code=exc.code,
                message=exc.message,
                details=exc.details,
                usage=outcome.usage,
            )
        return outcome

    def _run_inline(self, claim: Claim) -> Outcome:
        settings = self.state.settings
        job_id, run_id, project_id = claim.job_id, claim.run_id, claim.project_id
        kind, payload, staging = claim.kind, claim.payload, claim.staging
        exec_ctx = ExecutionContext(staging, self.state.limits)
        done = threading.Event()
        lease_lost = threading.Event()
        timed_out = threading.Event()
        started = time.monotonic()

        def beat() -> None:
            while not done.wait(settings.job_heartbeat_seconds):
                cancel = self._heartbeat(job_id)
                if cancel is None:
                    lease_lost.set()
                    exec_ctx.cancel()
                    return
                if cancel:
                    exec_ctx.cancel()
                if settings.job_timeout_s and time.monotonic() - started > settings.job_timeout_s:
                    timed_out.set()
                    exec_ctx.cancel()  # cooperative only in inline mode

        heart = threading.Thread(target=beat, name=f"heartbeat-{job_id[:8]}", daemon=True)
        heart.start()
        outcome = Outcome(state=jobq.JobState.FAILED)
        try:
            sessions = scoped_sessions(self.state.sessions, project_id)
            ctx = JobContext(
                job_id=job_id,
                run_id=run_id,
                project_id=project_id,
                payload=payload,
                sessions=sessions,
                store=ProjectScopedStore(
                    self.state.store.root,
                    self.state.store.remote,
                    sessions=sessions,
                    project_id=project_id,
                    staging_root=staging,
                ),
                exec_ctx=exec_ctx,
                secret=claim.secret,
                settings=settings,
            )
            outcome = Outcome(state=jobq.JobState.SUCCEEDED, result=self.inline_handlers[kind](ctx))
        except OperationCancelledError:
            if timed_out.is_set():
                outcome = Outcome(
                    jobq.JobState.FAILED,
                    code="job_timeout",
                    message=f"The job exceeded its {settings.job_timeout_s}s time limit.",
                )
            else:
                outcome = Outcome(
                    jobq.JobState.CANCELLED, code="cancelled", message="The job was cancelled."
                )
        except EngineError as exc:
            outcome = Outcome(
                jobq.JobState.FAILED, code=exc.code, message=exc.message, details=exc.details
            )
        except Exception:  # job boundary: record a safe error, never a traceback
            log.exception("job=%s failed unexpectedly", job_id)
            outcome = Outcome(
                jobq.JobState.FAILED,
                code="internal_error",
                message="The job failed due to an unexpected error.",
            )
        finally:
            done.set()
            heart.join(timeout=5)
        outcome.lease_lost = lease_lost.is_set()
        outcome.usage = {
            "isolation": "inline",
            "wall_s": round(time.monotonic() - started, 3),
            "project_scope": PROJECT_SCOPE,
            "sandbox": {"mode": "none (inline mode)"},
            "memory_enforcement": "none (inline mode)",
            "timeout_enforcement": "cooperative (inline mode)",
            "peak_memory_bytes": self_peak_memory(),
            "peak_memory_source": "runner process ru_maxrss (includes the runner itself)"
            if not WINDOWS
            else None,
        }
        return outcome

    def _run_process(self, claim: Claim) -> Outcome:
        settings = self.state.settings
        job_id, run_id, project_id = claim.job_id, claim.run_id, claim.project_id
        kind, payload, staging = claim.kind, claim.payload, claim.staging
        limit_bytes = settings.job_memory_mb * MiB
        spec = ChildSpec(
            job_id=job_id,
            run_id=run_id,
            project_id=project_id,
            kind=kind,
            payload=payload,
            staging=str(staging),
            # Secrets job code never needs stay in the runner.
            settings=replace(
                settings,
                oidc_client_secret=None,
                service_token=None,
                secrets_key=None,
                metrics_token=None,
                signing_key=None,
                secrets_previous_keys=(),
            ),
            memory_limit_bytes=limit_bytes,
            duckdb_memory_limit=duckdb_budget(settings.job_memory_mb, settings.duckdb_memory_limit),
            handlers_module=settings.runner_handlers,
            trace_id=observability.trace_id.get(),
            secret=claim.secret,
            extra_ports=claim.extra_ports,
        )
        job_cgroup: cgroups.JobCgroup | None = None
        if self.job_root is not None:
            try:
                job_cgroup = cgroups.JobCgroup(
                    self.job_root,
                    job_id,
                    limit_bytes,
                    max_tasks=settings.job_max_tasks,
                    cpus=settings.effective_job_cpus,
                )
            except cgroups.CgroupError as exc:
                log.error("job cgroup unavailable: %s", exc)
                return Outcome(
                    jobq.JobState.FAILED,
                    code="memory_limit_unavailable",
                    message="The job's memory limit could not be applied, so it was not run.",
                )
            spec = replace(spec, cgroup=job_cgroup.relative)
        ctx = mp.get_context("spawn")
        control_r, control_w = ctx.Pipe(duplex=False)
        results_r, results_w = ctx.Pipe(duplex=False)
        proc = ctx.Process(
            target=child_main, args=(control_r, results_w, spec), name=f"axiom-job-{job_id[:8]}"
        )
        started = time.monotonic()
        proc.start()
        control_r.close()
        results_w.close()
        job_object: JobObject | None = None
        if WINDOWS:
            job_object = JobObject(limit_bytes, single_process=settings.job_sandbox != "off")
            job_object.assign(proc.pid or 0)
        placement_failed = False
        if job_cgroup is not None:
            try:
                job_cgroup.assign(proc.pid or 0)
            except OSError as exc:  # the child waits to be placed; never run it unlimited
                log.error("cannot place job process in %s: %s", job_cgroup.path, exc)
                placement_failed = True
                proc.kill()
        message: dict[str, Any] | None = None
        cancel_sent_at: float | None = None
        killed_reason: str | None = None
        lease_lost = False
        last_beat = time.monotonic()
        disk_limit = settings.job_disk_mb * MiB
        staging_peak = 0

        def kill() -> None:
            if job_object is not None:
                job_object.terminate()
            elif job_cgroup is not None:
                job_cgroup.kill()
            if job_object is None and proc.is_alive():
                proc.kill()

        try:
            while True:
                if results_r.poll(0.25):
                    try:
                        message = results_r.recv()
                    except EOFError:
                        message = None
                    break
                if not proc.is_alive():
                    if results_r.poll(0.5):  # final message may still be in flight
                        try:
                            message = results_r.recv()
                        except EOFError:
                            message = None
                    break
                now = time.monotonic()
                if now - last_beat >= settings.job_heartbeat_seconds:
                    last_beat = now
                    staging_peak = max(staging_peak, disk_usage(staging))
                    if staging_peak > disk_limit:
                        killed_reason = "disk_limit_exceeded"
                        kill()
                        break
                    cancel = self._heartbeat(job_id)
                    if cancel is None:
                        lease_lost, killed_reason = True, "lease_lost"
                        kill()
                        break
                    if cancel and cancel_sent_at is None:
                        cancel_sent_at = now
                        with contextlib.suppress(BrokenPipeError, OSError):
                            control_w.send("cancel")
                if cancel_sent_at is not None and now - cancel_sent_at > settings.cancel_grace_s:
                    killed_reason = "cancel_forced"
                    kill()
                    break
                if settings.job_timeout_s and now - started > settings.job_timeout_s:
                    killed_reason = "job_timeout"
                    kill()
                    break
            proc.join(15)
            if proc.is_alive():  # should not happen after terminate; last resort
                proc.kill()
                proc.join(5)
            staging_peak = max(staging_peak, disk_usage(staging))  # sampled; and at the end
            peak = job_object.peak_memory() if job_object is not None else None
            oom_killed = False
            cgroup_usage: dict[str, Any] = {}
            if job_cgroup is not None:
                job_cgroup.kill()  # anything the job left running
                peak, oom_killed = job_cgroup.peak_memory(), job_cgroup.oom_killed()
                cgroup_usage = {"limits": job_cgroup.limits, **job_cgroup.accounting()}
        finally:
            control_w.close()
            results_r.close()
            if job_object is not None:
                job_object.close()
            if job_cgroup is not None:
                job_cgroup.close()
        wall = round(time.monotonic() - started, 3)
        enf = enforcement(job_cgroup is not None)
        usage: dict[str, Any] = {
            "isolation": "process",
            "wall_s": wall,
            "memory_limit_bytes": limit_bytes,
            "memory_enforcement": enf.memory,
            "timeout_s": settings.job_timeout_s,
            "timeout_enforcement": "hard: parent terminates the job process",
            "exit_code": proc.exitcode,
            "terminated": killed_reason,
            "project_scope": PROJECT_SCOPE,
            "sandbox": (message or {}).get("sandbox")
            or {"mode": settings.job_sandbox, "mechanism": "unknown (process ended early)"},
            "disk_limit_bytes": disk_limit,
            "staging_peak_bytes": staging_peak,
            "disk_enforcement": "hard: staging size checked every heartbeat; per-file RLIMIT_FSIZE"
            if not WINDOWS
            else "staging size checked every heartbeat",
        }
        if cgroup_usage:
            usage["cgroup"] = cgroup_usage
        if peak is not None:
            usage |= {
                "peak_memory_bytes": peak,
                "peak_memory_source": (
                    "cgroup memory.peak"
                    if job_cgroup is not None
                    else "windows job object accounting"
                ),
            }
        elif message and message.get("child_peak_memory_bytes") is not None:
            usage |= {
                "peak_memory_bytes": message["child_peak_memory_bytes"],
                "peak_memory_source": "child ru_maxrss",
            }
        else:
            usage |= {
                "peak_memory_bytes": None,
                "peak_memory_source": "unavailable (process terminated)",
            }
        if lease_lost:
            return Outcome(jobq.JobState.FAILED, lease_lost=True, usage=usage)
        if placement_failed:
            return Outcome(
                jobq.JobState.FAILED,
                code="memory_limit_unavailable",
                message="The job's memory limit could not be applied, so it was not run.",
                usage=usage,
            )
        if oom_killed and (message is None or message.get("status") != "succeeded"):
            return Outcome(
                jobq.JobState.FAILED,
                code="memory_limit_exceeded",
                message="The job exceeded its memory budget.",
                usage=usage,
            )
        if killed_reason == "disk_limit_exceeded":
            return Outcome(
                jobq.JobState.FAILED,
                code="disk_limit_exceeded",
                message=f"The job wrote more than {settings.job_disk_mb} MiB and was stopped.",
                usage=usage,
            )
        if killed_reason == "job_timeout":
            return Outcome(
                jobq.JobState.FAILED,
                code="job_timeout",
                message=(
                    f"The job exceeded its {settings.job_timeout_s}s time limit and was stopped."
                ),
                usage=usage,
            )
        if killed_reason == "cancel_forced":
            return Outcome(
                jobq.JobState.CANCELLED,
                code="cancelled",
                message="The job was cancelled (terminated after the grace period).",
                usage=usage,
            )
        if message is None:
            near_limit = peak is not None and peak >= 0.95 * limit_bytes
            code = "memory_limit_exceeded" if near_limit else "job_process_crashed"
            text = (
                "The job exceeded its memory budget."
                if near_limit
                else f"The job process ended unexpectedly (exit code {proc.exitcode})."
            )
            return Outcome(jobq.JobState.FAILED, code=code, message=text, usage=usage)
        status = message["status"]
        if status == "succeeded" and not sandbox_held(settings.job_sandbox, message.get("sandbox")):
            # Defence in depth: the child fails closed itself; never accept a result from a
            # job that reports no sandbox when one is required.
            return Outcome(
                jobq.JobState.FAILED,
                code="sandbox_unavailable",
                message="The job sandbox was not confirmed, so the result was discarded.",
                usage=usage,
            )
        if status == "succeeded":
            return Outcome(jobq.JobState.SUCCEEDED, result=message.get("result"), usage=usage)
        if status == "cancelled":
            return Outcome(
                jobq.JobState.CANCELLED,
                code="cancelled",
                message="The job was cancelled.",
                usage=usage,
            )
        code, text, details = message["error"]
        return Outcome(
            jobq.JobState.FAILED, code=code, message=text, details=details or None, usage=usage
        )

    # -- serving -------------------------------------------------------------------------
    def _slot(self, slot: int) -> None:
        while not self.stop_event.is_set():
            try:
                worked = self.run_once()
            except Exception:
                log.exception("runner slot %d error", slot)
                worked = None
            if worked is None:
                self.stop_event.wait(self.state.settings.runner_poll_seconds)

    def _scheduler_loop(self) -> None:
        """Local scheduler: ticks while the runner runs (see axiom_api.scheduler)."""
        from axiom_api.scheduler import tick  # noqa: PLC0415

        interval = self.state.settings.scheduler_poll_seconds
        while not self.stop_event.is_set():
            try:
                tick(self.state.sessions)
            except Exception:
                log.exception("scheduler tick failed")
            self.stop_event.wait(interval)

    # -- registration (ADR-027) ---------------------------------------------------------
    def stats(self) -> dict[str, Any]:
        """Numbers for the registration row: this process, not its jobs."""
        proc = observability.process_stats()
        with self._counts_lock:
            finished = dict(self._finished)
        out: dict[str, Any] = {
            "cpu_seconds": round(proc["cpu_seconds"], 3),
            "jobs": finished,
            "object_store_errors": telemetry.counter_values(telemetry.OBJECT_STORE_ERRORS),
            "db_errors": telemetry.counter_values(telemetry.DB_ERRORS),
        }
        if "resident_bytes" in proc:
            out["resident_bytes"] = proc["resident_bytes"]
        return out

    def _slots(self) -> int:
        return max(1, self.state.settings.max_concurrent_jobs)

    def register(self) -> bool:
        try:
            with session_scope(self.state.sessions) as s:
                fleet.register_runner(
                    s,
                    runner_id=self.owner,
                    pool=self.state.settings.worker_pool,
                    slots=self._slots(),
                    version=__version__,
                )
            return True
        except Exception:  # noqa: BLE001 - retried by the registration loop
            log.warning("runner registration failed; retrying")
            return False

    def renew(self) -> None:
        with self._counts_lock:
            busy = self._busy
        with session_scope(self.state.sessions) as s:
            fleet.renew_runner(
                s,
                runner_id=self.owner,
                pool=self.state.settings.worker_pool,
                slots=self._slots(),
                busy=busy,
                version=__version__,
                stats=self.stats(),
                started_at=self.started_at,
            )

    def _registry_loop(self) -> None:
        interval = fleet.registry_interval(self.state.settings)
        while not self.stop_event.wait(interval):
            try:
                self.renew()
            except Exception:  # noqa: BLE001 - shows as a lost runner if it persists
                log.warning("runner registration not renewed; retrying")

    def unregister(self) -> None:
        try:
            with session_scope(self.state.sessions) as s:
                fleet.stop_runner(s, self.owner)
        except Exception:  # noqa: BLE001 - the row then ages into "lost"
            log.warning("runner stop not recorded")

    def serve(self) -> None:
        self.recover()
        self.maintenance()
        self.register()
        settings = self.state.settings
        log.info(
            "runner %s started (pool=%s, isolation=%s, sandbox=%s/%s, slots=%d, timeout=%ss, "
            "memory=%dMiB, enforcement=%s)",
            self.owner,
            settings.worker_pool,
            settings.job_isolation,
            settings.job_sandbox,
            sandbox.capability(),
            settings.max_concurrent_jobs,
            settings.job_timeout_s,
            settings.job_memory_mb,
            enforcement(self.job_root is not None).memory,
        )
        slots = [
            threading.Thread(target=self._slot, args=(i,), name=f"slot-{i}", daemon=True)
            for i in range(max(1, settings.max_concurrent_jobs))
        ]
        if settings.scheduler_enabled:
            slots.append(
                threading.Thread(target=self._scheduler_loop, name="scheduler", daemon=True)
            )
        slots.append(threading.Thread(target=self._registry_loop, name="registry", daemon=True))
        for t in slots:
            t.start()
        while not self.stop_event.is_set():
            self.recover_safely()
            self.stop_event.wait(max(5.0, settings.job_lease_seconds / 2))
        for t in slots:
            t.join(timeout=settings.cancel_grace_s + 30)
        self.unregister()
        log.info("runner %s stopped", self.owner)
