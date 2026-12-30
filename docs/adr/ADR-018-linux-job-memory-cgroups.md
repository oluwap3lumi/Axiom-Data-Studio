# ADR-018: Per-job memory limits on Linux with cgroup v2

- Status: accepted (2026-12-30)
- Supersedes the Linux row of the memory budget in ADR-006.

## Context

ADR-006 limited a Linux job process with `RLIMIT_AS`, the size of its virtual address space. Address space is not memory use. Native libraries reserve it per CPU core: glibc keeps up to 8 malloc arenas per core, and OpenBLAS and OpenMP start one thread, with its own buffers, per core.

Measured on Linux with 8 CPUs (Docker, Python 3.11, the locked dependencies), importing NumPy, SciPy, scikit-learn, statsmodels and DuckDB and running a small query and a matrix product:

| | Reserved address space (`VmPeak`) | Resident memory (`VmHWM`) |
|---|---|---|
| default | 3.97 GB | 0.31 GB |
| thread pools capped at 2, `MALLOC_ARENA_MAX=2` | 0.98 GB | 0.30 GB |

So a 2 GB budget rejected jobs that used 0.3 GB, and whether a job ran depended on the machine's core count. Linux CI started failing when the repository became public and GitHub gave it larger machines; production servers have more cores still. ADR-006 had listed cgroup v2 as the accurate alternative, deferred to server deployments.

## Decision

1. **cgroup v2 per job (`axiom_runner.cgroups`).** When the runner has a delegated cgroup, every job process gets its own cgroup:
   - `memory.max` = `AXIOM_JOB_MEMORY_MB`, so the kernel limits the resident memory and page cache of the job's whole process tree;
   - `memory.swap.max` = 0, so the budget is real memory;
   - `memory.oom.group` = 1, so an out-of-memory kill stops the whole job.

   The runner records `memory.peak` as peak memory and reports an `oom_kill` in `memory.events` as `memory_limit_exceeded`. On timeout, cancellation or lease loss it kills the job's whole tree with `cgroup.kill`, then removes the cgroup. `RLIMIT_AS` is not set in that case.
2. **Where job cgroups go.**
   - `AXIOM_JOB_CGROUP_ROOT` names an existing delegated directory with no processes.
   - Otherwise the runner's own cgroup is used, if it is delegated and the runner is its only process. This is the case for a systemd service with `Delegate=memory`. The runner moves itself into the leaf `axiom-runner`, because cgroup v2 enables controllers only on cgroups without processes of their own, and creates `axiom-job-<job id>` beside it.
   - A cgroup shared with other processes is never taken over.
3. **Modes (`AXIOM_JOB_CGROUP`):**
   - `auto` (default) uses cgroups when available and otherwise logs the reason and falls back to `RLIMIT_AS`.
   - `required` stops the runner at start-up with the reason; on Windows and macOS it always fails.
   - `off` always uses the fallback.

   Server deployments use `required`, like `AXIOM_JOB_SANDBOX=required`.
4. **Fail closed in the job.** The job process carries its expected cgroup in its spec. Before any job code runs, it waits (up to 10 s) until `/proc/self/cgroup` shows that cgroup. If it never does, it reports `memory_limit_unavailable` and exits. If the runner cannot create the cgroup or place the process, the job fails with the same code. Python start-up runs for a few milliseconds before placement, the same as with the Windows Job Object.
5. **Thread caps for every job process.** Job processes inherit these from the runner, and values the operator sets win:
   - `OMP_NUM_THREADS`, `OPENBLAS_NUM_THREADS`, `MKL_NUM_THREADS`, `BLIS_NUM_THREADS`, `VECLIB_MAXIMUM_THREADS` and `NUMEXPR_MAX_THREADS` = `AXIOM_DUCKDB_THREADS`;
   - `MALLOC_ARENA_MAX` = 2.

   This makes the `RLIMIT_AS` fallback independent of the core count (about 1 GB of base address space). It also stops one job's native libraries from using every core while `AXIOM_MAX_CONCURRENT_JOBS` jobs share the machine.

Only the runner writes cgroup files. Job processes only read `/proc/self/cgroup`, which the Landlock policy (ADR-015) already allows. No dependency was added; the module uses the standard library.

## Consequences

- On a server with delegation, the budget means what it says, regardless of core count. Each run's `resource_usage.memory_enforcement` says which mechanism applied.
- Without delegation, for example a desktop session or a container without a writable cgroup filesystem, the fallback remains. Budgets need about 1 GB of headroom above real use, as documented.
- Heavy linear algebra uses at most `AXIOM_DUCKDB_THREADS` threads per job. Operators can raise it, or set the variables above themselves.
- A runner started through `uv run` or a shell shares its cgroup with that parent, so auto-delegation is refused. Start `axiom-runner` directly, or set `AXIOM_JOB_CGROUP_ROOT`.

## Verification

- Unit tests (`tests/unit/test_job_cgroups.py`) cover root discovery and validation, refusal of shared, root and v1 cgroups, path restrictions, limits and accounting, and the job process refusing to run outside its cgroup. They use a fake cgroup tree and run on every OS.
- Integration tests (`tests/integration/test_isolation.py`) cover:
  - `required` failing closed;
  - `off`;
  - the thread caps;
  - on Linux with a delegated cgroup, a job under budget running with cgroup enforcement, a job allocating 3 GB under a 1 GB budget stopped with `memory_limit_exceeded`, and job cgroups removed.
- Linux CI runs the whole suite inside a delegated cgroup (`scripts/ci-job-cgroup.sh`), so kernel enforcement is exercised, not simulated.

## Alternatives considered

- **A higher `RLIMIT_AS` only.** It still depends on core count and still is not a memory limit.
- **Polling resident memory from the runner.** A fast allocation can overshoot between polls, so it is not a hard limit.
- **systemd-run per job.** It needs a user systemd manager or root, and adds a process and D-Bus dependency per job.
- **Containers per job.** Rejected in ADR-006: no Docker requirement.
