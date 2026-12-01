# ADR-006: Execution hardening (isolation, limits, cancellation) and backup/restore

- **Status:** accepted
- **Date:** 2026-12-01
- **Context:** pre-P3 hardening before computationally expensive statistical methods.

## Execution contract

| Concern | Mechanism | Hard or advisory |
|---|---|---|
| Isolated background execution | Each job runs in a **spawned child process** (`AXIOM_JOB_ISOLATION=process`, default). The runner process owns the lease/heartbeat and finalisation. `inline` mode exists only for fast unit tests. | hard (separate process) |
| Job timeout | `AXIOM_JOB_TIMEOUT_S` (default 3600). The parent terminates the job process (Windows: `TerminateJobObject`, kills the whole tree; POSIX: `SIGKILL`). Recorded as `job_timeout`. | hard |
| Cancellation | `cancel_requested` ⇒ cooperative message to the child (engine checks + DuckDB `interrupt`); after `cancel_grace_s` (10 s) the process is terminated. The job is `cancelled` only once the work has stopped; `resource_usage.terminated` says whether it stopped itself or was killed. | cooperative, then hard |
| Memory budget | `AXIOM_JOB_MEMORY_MB` (default 4096). **Windows:** Job Object `JOB_OBJECT_LIMIT_JOB_MEMORY` (committed memory of the process tree). **Linux:** `RLIMIT_AS` set in the child before work (virtual address space). DuckDB `memory_limit` = 60% of the budget so DuckDB spills/fails gracefully first. **Other OSes:** advisory (DuckDB limit + monitoring only). | hard on Windows/Linux; advisory elsewhere |
| Runner death | Windows: `JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE` terminates job processes when the runner dies. Linux: `PR_SET_PDEATHSIG=SIGKILL`. Lease expiry then marks the job (and unfinished node runs) `interrupted`; retry creates a linked run. | hard (OS) + recovery |
| Temporary artifacts | Each job gets a private `staging/<uuid>` directory created and **always removed by the parent** (success, failure, timeout, kill, crash). Stale staging (>24 h) is removed at runner start. | guaranteed by parent |
| Atomic publication | Unchanged (ADR-001): content-addressed blob via atomic rename, then one metadata transaction. A kill mid-transaction rolls back; blobs without metadata are reported as orphans, never deleted automatically. | atomic |
| Resource reporting | `runs.resource_usage` (migration `0005`): isolation mode, wall time, memory limit and enforcement, timeout enforcement, exit code, termination reason, peak memory and its source (Windows Job Object accounting; Linux child `ru_maxrss`; unavailable if killed on POSIX). | measured |
| Concurrent job limit | `AXIOM_MAX_CONCURRENT_JOBS` (default 1, Build.md §3.2). The runner runs that many slots; claims stay atomic. | enforced |

**Caveats (documented, not hidden):** on Windows the Job Object is assigned immediately after process start, so a few milliseconds of interpreter start-up run before the limit applies. `RLIMIT_AS` limits address space, which exceeds resident memory, so budgets need headroom. **None of this is a security sandbox:** job processes run as the same user with full filesystem and network access. DuckDB's `enable_external_access=false` (SQL workspace) is a database-level restriction, not an operating-system sandbox.

**Alternatives considered:** Linux cgroups v2 (accurate RSS limits, but needs delegated cgroup permissions and systemd integration — revisit for server deployments, P8); Docker/containers (rejected: no Docker requirement for the local experience); pywin32 (avoided: ctypes is sufficient and adds no dependency).

## Backup and restore

`axiom-admin backup|verify|restore` (`apps/api/src/axiom_api/backup.py`):
- metadata via SQLite's **online backup API** (consistent while the app runs; never a raw copy of the WAL database);
- every blob referenced by the snapshot, verified against its sha256 name while archiving;
- a manifest with schema revision, entity counts and per-file sha256; secrets, staging and logs excluded;
- restore only into an **empty** directory, after verifying member paths, checksums and SQLite integrity; older schemas are migrated; a new service token is generated on first start.

## Verification

`tests/integration/test_isolation.py` (8 tests with real spawned processes: success + usage, hard timeout, forced cancel after grace, cooperative cancel, memory budget, crash, staging cleanup, two concurrent slots overlapping, production import/profile handlers inside isolated processes). `tests/integration/test_backup_restore.py` (round trip preserves datasets, digests, previews, profiles, workflow revisions, node runs and lineage; tampering, path traversal and non-empty targets rejected; CLI).
