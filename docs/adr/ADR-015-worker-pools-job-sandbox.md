# ADR-015: Worker pools, project scope and the job sandbox

- Status: accepted (P8.3, 2026-12-24)

## Context

Build.md P8 asks for "isolated worker pools" and to "test cross-tenant isolation and worker sandboxing before public deployment". Until P8.2, open item 2 of the multi-user threat model said:

- Jobs of all projects ran in one runner pool, as one OS user, sharing one data directory.
- A bug in a job handler could read another project's data.
- Job processes had hard memory and time limits (ADR-006) but full access to files, programs and the network.

Job handlers parse untrusted files (CSV, Excel, Parquet, JSON, documents) with native libraries (DuckDB, PyArrow, openpyxl, scikit-learn). A parser bug that lets a crafted file run code is the case to limit.

Constraints:

- Local mode must keep working on Windows without Docker.
- No Kubernetes or container orchestration without a concrete need (AGENTS.md).
- One organisation per deployment (ADR-013).

## Decisions

1. **Worker pools are a property of the project.**
   - `projects.worker_pool` defaults to `default`.
   - A job copies its project's pool when queued (`jobs.pool`, migration `0014_worker_pools`).
   - A runner started with `AXIOM_WORKER_POOL=<name>` claims only that pool's jobs. The claim query filters on the pool, which is indexed with the state.
   - Operators assign pools with `axiom-admin set-pool <project id> <pool>`. That also moves the project's queued jobs; running jobs finish where they are. The change is written to the audit log. `axiom-admin pools` lists pools, project counts and queued jobs.
   - No API or UI for pools yet. Assigning them is an operator task, like backups.
   - Pools are the boundary between groups of projects. Each pool's runner should run as its own OS user (or on its own host or VM) with its own `AXIOM_HOME`. Then one pool's jobs cannot reach another pool's cache, staging or process memory, whatever happens inside a job.
2. **Every job sees only its own project, in both execution modes** (`axiom_api.persistence.scope`).
   - Handlers receive a scoped session factory.
     - Every ORM SELECT, UPDATE, DELETE, `Session.get` and relationship load gets a criterion for each entity (`with_loader_criteria`, from the SQLAlchemy ORM; documented upstream).
     - Rows of other projects are simply absent, matching the 404 that non-members get from the API.
   - Writes are checked before each flush:
     - A row of another project, a child row whose parent is not in the project, or a new project is refused with `project_scope_violation`. Nothing is written.
     - Raw SQL (`text()`) and ORM bulk inserts are refused.
     - Users, sessions, members, the audit log and copilot conversations are invisible to jobs.
   - Handlers receive a scoped artifact store. It opens content only through a locator that an artifact of the project references, or that the job stored itself. A new index on `artifacts.locator` keeps that check cheap.
   - Every mapped class must have a rule. An unclassified table makes scoped sessions refuse to start, and a test checks this.
   - This guards against bugs in job code. It is not a boundary against code that is already compromised, because that code runs in the same process as the guard.
3. **OS sandbox of job processes** (`axiom_runner.sandbox`, `AXIOM_JOB_SANDBOX=auto|required|off`, default `auto`).
   - **Linux with Landlock** (kernel ≥ 5.19; Landlock is an unprivileged Linux security module, documented at docs.kernel.org/userspace-api/landlock.html). It is applied inside the job process, after it connects to storage and before any job code runs:
     - Files: read-only access to the Python runtime and system libraries, and read access to the model signing key. Read-write access only to the job's own staging directory and the blob cache, plus the metadata database files in local SQLite mode.
       - A directory that contains `AXIOM_HOME` is never granted, even if it is on `sys.path`.
       - The API service token, other jobs' staging and other pools' data cannot be opened.
     - Programs: no execute right anywhere, so no program can be started.
     - Network (ABI ≥ 4, kernel ≥ 6.7): no TCP listening. Outgoing TCP goes only to the configured PostgreSQL and object store ports. Landlock does not cover UDP.
     - Signals and abstract Unix sockets (ABI ≥ 6, kernel ≥ 6.12): scoped to the sandbox.
     - `no_new_privs` is set.
   - **Windows**: the job's Job Object gets an active-process limit of one, so the job cannot start programs. Files and the network are **not** restricted, and the run record says so.
   - **Elsewhere**: nothing is applied, and that is recorded.
   - `auto` applies what the computer supports. `required` makes the runner refuse to start unless the full Linux sandbox is available, and fails any job whose sandbox cannot be applied. Internet deployments should use `required`.
   - Every run's `resource_usage` records the project scope and what the sandbox actually applied: mechanism, ABI, file, program, network and signal rules.
   - Landlock was chosen over:
     - seccomp: it filters system calls, not paths, and is hard to keep correct across Python libraries.
     - Namespaces and containers: these need privileges or user namespaces, and would add a container runtime to local mode.
     - AppArmor/SELinux: these need root and distribution-specific profiles.
     - Landlock needs no privileges and no new dependencies; it is called through `ctypes`.
4. **Fewer secrets reach jobs.**
   - The job process no longer loads or creates the API service token.
   - The settings sent to a job have the OIDC client secret and service token removed.
   - `axiom-runner` removes `AXIOM_OIDC_CLIENT_SECRET`, `AXIOM_SERVICE_TOKEN` and `ANTHROPIC_API_KEY` from its environment before starting jobs (job processes inherit it).
   - Jobs still hold the database and object store credentials they need to work.
5. **Temporary files stay in the job's staging directory.** `TMPDIR`, `TEMP`, `TMP`, `SQLITE_TMPDIR` and Python's `tempfile` point there, and the job store's scratch directories are made inside it.

## Consequences

- Pool isolation is as strong as the separation the operator sets up. Two pools run as the same OS user on one host can read each other's files, outside the sandbox and through `/proc`.
- All pools share one database role and one bucket. A compromised job can therefore read every project's metadata and artifact content through those credentials: the project scope runs inside the job process, so it does not stop that. Per-pool database roles with PostgreSQL row-level security, and per-pool bucket prefixes and credentials, would close this. They are not implemented; recorded in the threat model.
- No sandbox on Windows beyond the process limit. Server deployments that face the internet should run runners on Linux with `AXIOM_JOB_SANDBOX=required`.
- DNS lookups over UDP and outgoing TCP to the allowed ports are still possible from a compromised job. A job could, for example, reach another service listening on the PostgreSQL port.
- Landlock does not limit `fork()`. Process count is bounded only by the memory limit; use a cgroup `pids` limit (for example systemd `TasksMax`) for the runner's service.
- The sandbox is evidence-tested on Linux (Docker locally, GitHub's Ubuntu runners in CI, with `AXIOM_TEST_REQUIRE_SANDBOX=1` so it cannot silently skip) and on Windows (process limit only).
