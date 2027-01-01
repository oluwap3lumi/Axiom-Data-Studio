# Axiom Data Studio

[![CI](https://github.com/oluwap3lumi/axiom-data-studio/actions/workflows/ci.yml/badge.svg?branch=main)](https://github.com/oluwap3lumi/axiom-data-studio/actions/workflows/ci.yml)
[![License: Apache-2.0](https://img.shields.io/badge/license-Apache--2.0-blue.svg)](LICENSE)

Local-first data engineering and analytical workbench. **Status: early development** — Phases P0 to P8 of the roadmap are implemented. P0–P7 are for one user on one computer. P8 adds an optional server mode for teams, which is not yet ready for an internet deployment (see the [deployment review](docs/deployment/server-review.md)). See [docs/PROGRESS.md](docs/PROGRESS.md) for exactly what works and what does not; [Build.md](Build.md) is the full specification and roadmap (not a list of implemented features).

## What works today

- Projects: create / list / open (persisted in local SQLite; survives restarts).
- Import **CSV, XLSX and Parquet**: streamed upload with size limit and SHA-256, format detected from content → inspection (CSV: encoding UTF-8/UTF-16/Latin-1, delimiter, header, leading lines; XLSX: worksheet and header row, cached values only — formulas never evaluated, macros rejected, external links not resolved; Parquet: typed schema) → you confirm names, logical types, decimal precision/scale, units and which columns to keep → every record validated → **immutable Parquet snapshot**. Records that fail are excluded **with located evidence** (CSV line / worksheet row / Parquet row), or the import fails if you choose so. Original bytes are kept unchanged.
- Data-quality rules (`quality.basic` v1): not-null, uniqueness (single/composite keys), numeric/temporal ranges, allowed values, plus import type conformance — exact counts, denominators, thresholds and row-level evidence. Definitions: [docs/methods/quality-basic.md](docs/methods/quality-basic.md).
- Dataset catalog, immutable version history, paginated preview (source row order).
- Profile (method `profile.basic` v1), exact or seeded-sample mode with explicit metadata: rows, duplicates, nulls, distinct, numeric summary (finite-only, sample s.d., type-7 quantiles, NaN/±∞ counted separately), histograms, box summaries, top values, Pearson correlations with paired *n*, scatter plots (seeded sample beyond 2,000 points, labelled). Every result carries method version, input digest, limitations and environment provenance. Definitions: [docs/methods/profile-basic.md](docs/methods/profile-basic.md).
- Downloads: normalized Parquet, original source file, profile JSON/CSV/HTML, quality JSON/CSV, rejected-record evidence JSON. CSV exports are protected against spreadsheet formula injection; HTML is static.
- **Visual workflows**: drag nodes onto a canvas, connect typed ports, configure nodes in a schema-driven inspector with columns inferred from upstream nodes. 16 built-in nodes (source, select/drop/rename/cast, filter, missing values, deduplicate, sort, derive with a safe expression language, group/aggregate, join with cardinality validation, union, quality gate, profile, export). Drafts autosave; runs execute immutable, validated revisions with pinned dataset versions; deterministic outputs; per-node cache; fail-fast with skipped descendants; cancellation; live node status, diagnostics, output previews and downloads. Definitions: [docs/methods/workflow-nodes.md](docs/methods/workflow-nodes.md).
- **Lineage**: every workflow output is linked to its inputs; a dataset's Lineage tab lists everything derived from it.
- **SQL workspace**: read-only SELECT over selected dataset versions, AST-allowlisted and executed in an isolated, locked-down process with row and time limits.
- **CLI and portable manifests**: `uv run axiom run manifest.json --input <version_id>=<file.parquet>` replays a revision without the UI (byte-identical results); `axiom export-sql` emits DuckDB SQL for the relational subset.
- Durable local job queue with a runner (claim / heartbeat / cooperative cancel / interrupted-on-crash / retry) and a run panel in the UI.

- **Statistics (P3)**: 24 registered methods: descriptive (summary, frequency, crosstab, missingness, outliers), diagnostic KPI analytics with an explicit metric contract (trend, breakdown/Pareto, variance/contribution with exact reconciliation, anomaly screening), hypothesis tests (t-tests, Mann–Whitney, Wilcoxon, ANOVA + post-hoc, Kruskal–Wallis, χ², Fisher, bootstrap, permutation, multiplicity correction), correlation and linear/logistic regression with diagnostics, and power/sample size. A deterministic method advisor (no LLM) recommends methods; the **Statistical Lab** shows configuration and assumptions before anything runs, then results with effect sizes, intervals, assumption checks, charts, exports and conversion to workflow nodes. Same engine via API, `axiom analyze` and workflow nodes. Validated against NIST StRD, published R outputs and independent implementations: [docs/methods/](docs/methods/).
- **Predictive models (P4)**: regression, classification, clustering and forecasting on the **Models** page. scikit-learn pipelines fit preprocessing on training rows only. Supported splits are random, stratified, group and time, with verified train/test separation. Models are selected by training-only cross-validation and compared with a baseline. Held-out metrics come with bootstrap intervals, plus permutation importance, coefficients and a model card. Forecasting supports naive, seasonal naive, ETS and ARIMA, with rolling-origin backtests and prediction intervals. Stored models are signed with a per-workspace key and verified before loading; there is no model import. Scoring checks the feature schema and writes a new dataset version. The same engine runs behind the API and `axiom train`. See [ADR-008](docs/adr/ADR-008-predictive-analytics.md) and [docs/methods/predictive.md](docs/methods/predictive.md).
- **Causal analysis (P5A)**: on the **Causal** page you author the causal graph (DAG, with latent variables) and confirm each causal assumption explicitly. Axiom checks whether the graph identifies the effect (back-door criterion) and only then estimates the ATE, by regression adjustment or IPW, with overlap, balance and refutation checks. Non-identifiable graphs produce no estimate. Difference-in-differences takes explicit groups and periods, with pre-trend diagnostics. See [ADR-009](docs/adr/ADR-009-causal-analysis.md) and [docs/methods/causal.md](docs/methods/causal.md).
- **Mechanistic lab (P5B)**: curated ODE/stock-flow templates (first-order decay/degradation, inventory stock-flow) with explicit equations, checked units and bounds, a choice of solver and tolerance, simulation compared with the analytic solution, and calibration to observations with a time-ordered holdout. It reports parameter uncertainty and sensitivity, and labels fixed (structural) and fitted (empirical) quantities. See [docs/methods/mechanistic.md](docs/methods/mechanistic.md).
- **Qualitative workspace (P5C)**: code interviews and open answers on the **Qualitative** page. Texts are immutable and versioned, codebooks keep every revision, and each code points to the exact words it came from. Keyword suggestions are opt-in, local, and count only after approval. Includes memos, code co-occurrence, comparison by respondent attribute, evidence exports, and joining code counts to a dataset with unmatched ids listed. See [docs/methods/qualitative.md](docs/methods/qualitative.md).
- **Decision Lab (P6)**: linear and integer optimisation (HiGHS via SciPy) from explicit models or templates (resource allocation, transportation, shift scheduling). Solver statuses are honest, and every solution is checked independently before it is shown. Also provides shadow prices, sweeps, scenarios and seeded Monte Carlo with constraint-violation probabilities. Decision briefs record a checked recommendation and a named person's approval; nothing is executed. Same engine via `axiom optimize`. See [ADR-010](docs/adr/ADR-010-prescriptive-analytics.md) and [docs/methods/prescriptive.md](docs/methods/prescriptive.md).
- **Workflow export (P7.1)**: **Export code** in the workflow editor (or `axiom export`) produces a runnable bundle: Python script, notebook with one cell per node, DuckDB SQL where SQL can express the node, a capability map, pinned requirements and a README. Data is excluded unless you opt in. Portable workflows can be imported into another workspace against the same input snapshots. See [docs/methods/workflow-export.md](docs/methods/workflow-export.md).
- **Reports and schedules (P7.2)**: the **Reports** page assembles stored results (statistics, models, decision runs, workflow outputs) and your own text. Every number in a render is quoted from a checksummed artifact with its method, and **Verify** re-checks it. Export as HTML, JSON or CSV. The **Schedules** page runs a saved workflow revision or renders a report hourly, daily, weekly or monthly in a named time zone (DST-aware). Each occurrence is recorded once, overlapping runs are skipped, and missed times are skipped or run once (your choice). **Schedules run only while the Axiom runner is running** (`pnpm dev`); set `AXIOM_SCHEDULER=off` to disable. See [docs/methods/reports-and-scheduling.md](docs/methods/reports-and-scheduling.md).
- **AI copilot (P7.3, optional, off by default)**: with `AXIOM_AI_PROVIDER=anthropic` and your own Anthropic credentials, the **Copilot** page helps choose methods, draft workflows and explain stored results. It sees names and types only; you approve every change, run, result value and raw row before it happens or is sent. Values in answers are inserted from stored results, and any other number is withheld. Token and cost limits apply per conversation. Everything else works without it. See [ADR-011](docs/adr/ADR-011-ai-copilot.md) and [docs/methods/copilot.md](docs/methods/copilot.md).

- **Release package (P7.4)**: `corepack pnpm release` builds one zip that runs on Windows, Linux and macOS with uv and Node.js installed. See [install guide](docs/INSTALL.md) and [ADR-012](docs/adr/ADR-012-release-packaging.md).

New here? Follow the [walkthroughs](docs/WALKTHROUGHS.md): four short tours on synthetic data.

Not implemented: a native desktop build, and everything after P7 in Build.md.

## Requirements

| Tool | Version used | Install |
|---|---|---|
| uv | 0.13+ | https://docs.astral.sh/uv/ (downloads Python 3.11 for the project automatically) |
| Node.js | 22+ (24 LTS tested) | https://nodejs.org |
| pnpm | 12.25.1 (pinned via `packageManager`) | bundled with Node through **corepack** — no global install needed |

No Docker, cloud account or API key is required.

## Setup and run (Windows PowerShell; same commands on Linux/macOS)

```powershell
uv python install 3.11
uv sync --locked
corepack pnpm install --frozen-lockfile    # or `pnpm install --frozen-lockfile` if pnpm is on PATH
corepack pnpm dev                          # migrates, then starts API :8000, runner, UI :3000
```

Open http://127.0.0.1:3000. Press **Ctrl+C** to stop all services. Data lives in `.axiom/` (git-ignored); set `AXIOM_HOME` to use another folder, `AXIOM_API_PORT` / `AXIOM_WEB_PORT` to change ports (see `.env.example`).

Tip: `corepack enable` (may need an elevated shell on Windows) puts `pnpm` on PATH so you can drop the `corepack` prefix.

### Running services separately

```powershell
$env:AXIOM_HOME = "$PWD\.axiom"
uv run axiom-migrate            # migrations + local service token
uv run axiom-api                # http://127.0.0.1:8000  (loopback only)
uv run axiom-runner             # job runner
# in apps/web:
$env:AXIOM_API_URL = "http://127.0.0.1:8000"; corepack pnpm dev
```

### CLI (no UI needed)

```powershell
# manifest from GET /api/v1/workflow-revisions/<id>/manifest; inputs = downloaded snapshots
uv run axiom validate manifest.json --input <version_id>=orders.parquet
uv run axiom run manifest.json --input <version_id>=orders.parquet --out out
uv run axiom export-sql manifest.json --target <node_id> --input <version_id>=orders.parquet
uv run axiom analyze data.parquet --method test.t_independent --config @t.json --out result.json
uv run axiom train data.parquet --config @train.json --out model.json --predictions held_out.parquet
uv run axiom export manifest.json --out bundle/        # runnable script, notebook, SQL
uv run axiom optimize --model @model.json --config '{"kind": "solve"}'
```

### Backup and restore

```powershell
uv run axiom-admin backup backups                  # consistent snapshot, safe while running; never overwrites
uv run axiom-admin signing-key                     # note the public key; restore needs it
uv run axiom-admin verify backups/axiom-backup-<UTC>.zip --require-signature
uv run axiom-admin restore backups/axiom-backup-<UTC>.zip --home D:/axiom-restored --public-key <key>   # empty directory only
```

Each archive has a signature file beside it (`.sig.json`). Restore refuses an archive that is not signed by a trusted key, and checks the restored data (counts, references, object checksums, audit chain) before reporting success. To encrypt backups, create a key pair once with `uv run axiom-admin backup-keygen backup-identity.key`, keep that file somewhere safe and offline, and set `AXIOM_BACKUP_RECIPIENT` to the printed public key. Then pass `--identity backup-identity.key` to `verify` and `restore`. Server mode refuses unencrypted backups. Scheduling, retention (`backup-prune`), locked off-site copies (`--push`, `AXIOM_BACKUP_S3_*`), recovery objectives, the restore runbook and the restore drill: [docs/operations/backup-and-recovery.md](docs/operations/backup-and-recovery.md) ([ADR-020](docs/adr/ADR-020-encrypted-backups.md), [ADR-028](docs/adr/ADR-028-backup-disaster-recovery.md)).

Jobs run in isolated processes with a hard timeout and memory budget (Windows Job Objects; Linux per-job cgroup v2 `memory.max` when the runner has a delegated cgroup, otherwise `RLIMIT_AS`, see [ADR-018](docs/adr/ADR-018-linux-job-memory-cgroups.md)); see [ADR-006](docs/adr/ADR-006-execution-hardening-backup.md) for what is enforced versus advisory.

### Server mode with sign-in (in development, P8)

Local mode needs no sign-in and stays the default. Server mode (`AXIOM_AUTH=oidc`) lets several people use one Axiom with their organisation's OpenID Connect sign-in, project roles (viewer, editor, owner) and an audit log (hash-chained, append-only, with hourly signed checkpoints copied to a locked external bucket: [docs/operations/audit.md](docs/operations/audit.md), [ADR-029](docs/adr/ADR-029-audit-tamper-evidence.md)); settings are listed in `.env.example`, design in [ADR-013](docs/adr/ADR-013-server-mode-auth-rbac-audit.md) and [ADR-022](docs/adr/ADR-022-oidc-hardening.md), provider setup (generic and Keycloak) in [docs/deployment/oidc.md](docs/deployment/oidc.md). Administrators need a grant bound to their account as well as a listed, verified address; `axiom-admin users`, `user-disable`, `sessions-revoke`, `admin-grant` and `project-owner` are the operator's controls. It is **not yet ready for an internet deployment**: see the open items in the [multi-user threat model](docs/security/multi-user-threat-model.md).

Trying it needs Docker for the test identity provider (Keycloak, test users `ada` and `grace`, password `test-only-password`):

```powershell
docker compose -f deploy/test/compose.yaml up -d --wait
$env:AXIOM_TEST_SERVICES="1"; uv run pytest -m services        # tests against real Keycloak
uv run axiom-admin audit-verify                                   # check the audit chain and checkpoints
docker compose -f deploy/test/compose.yaml down
```

Several hosts can share one deployment by keeping metadata in PostgreSQL (`AXIOM_DATABASE_URL`) and artifact content in S3-compatible object storage (`AXIOM_S3_BUCKET` and related settings in `.env.example`); design in [ADR-014](docs/adr/ADR-014-server-storage-postgres-s3-backups.md). PostgreSQL connections are always verified TLS, and the API and runner refuse superusers and administrative roles. For a team deployment, create separate owner, app and worker roles with [`deploy/postgres/provision.sql`](deploy/postgres/provision.sql) and follow [docs/deployment/postgresql.md](docs/deployment/postgresql.md) ([ADR-023](docs/adr/ADR-023-postgresql-hardening.md)): `axiom-migrate` changes the schema as the owner, `axiom-admin database-check` reports what a role may do. Secrets and keys come from your secret manager (every secret also accepts `NAME_FILE`); server mode requires `AXIOM_SECRETS_KEY` and `AXIOM_SIGNING_KEY` and refuses test values. Inventory, rotation and compromise runbooks: [docs/deployment/secrets.md](docs/deployment/secrets.md) ([ADR-025](docs/adr/ADR-025-secrets-and-key-lifecycle.md)); `axiom-admin secrets-check` reports where each secret comes from. The bucket must be private and encrypted: set `AXIOM_S3_SSE` (required in server mode), and follow [docs/deployment/object-storage.md](docs/deployment/object-storage.md) ([ADR-024](docs/adr/ADR-024-object-storage-hardening.md)) with the AWS and MinIO examples in [`deploy/s3/`](deploy/s3/). The API and runner refuse to start on a publicly readable bucket, `axiom-admin storage-check` reports the bucket's exposure, encryption and versioning, and `axiom-admin storage-delete-orphans` deletes unreferenced content only with `--confirm`. `axiom-admin backup` and `restore` work the same way there, and moving a local workspace onto server storage is a backup followed by a restore with those settings. To run the whole Python test suite on PostgreSQL and S3 (the compose file also starts both):

```powershell
docker compose -f deploy/test/compose.yaml up -d --wait postgres s3
$env:AXIOM_TEST_DATABASE_URL="postgresql://axiom:test-only-password@127.0.0.1:55432/axiom"
$env:AXIOM_TEST_S3_ENDPOINT="http://127.0.0.1:58333"; $env:AXIOM_TEST_S3_BUCKET="axiom-test"
$env:AXIOM_TEST_S3_ACCESS_KEY_ID="axiom-test-access"
$env:AXIOM_TEST_S3_SECRET_ACCESS_KEY="axiom-test-only-secret-key"
uv run pytest                                                     # each test: own database + prefix
```

Rate limits ([ADR-019](docs/adr/ADR-019-rate-limits.md)): in server mode each signed-in user has a read and a write budget, and each client address has a sign-in budget with a 15-minute lock-out after 10 failed sign-ins (`429` with `Retry-After`). Set `AXIOM_TRUSTED_PROXY_HOPS` on the web server so it can tell clients apart behind your proxy.

HTTPS ([ADR-021](docs/adr/ADR-021-https-reverse-proxy.md)): a tested nginx configuration is in [`deploy/nginx/`](deploy/nginx/), with a step-by-step guide in [docs/deployment/https-reverse-proxy.md](docs/deployment/https-reverse-proxy.md). In server mode `AXIOM_PUBLIC_URL` must be an `https://` origin. The web server redirects or refuses anything that did not arrive over https through the trusted proxy, and sends HSTS (`AXIOM_HSTS_*`). Testing on one computer over `http://127.0.0.1` needs `AXIOM_ALLOW_LOOPBACK_HTTP=1`.

Job isolation between projects (P8.3, [ADR-015](docs/adr/ADR-015-worker-pools-job-sandbox.md)):

- Job code only sees its own project's records and files, in every mode.
- On Linux, each job process runs in a Landlock sandbox: it can't open files outside its runtime, staging space and the blob cache, can't start programs, and can only make outgoing TCP connections to the storage ports.
- On Windows, a job can't start other processes, but its file and network access is not restricted.
- `AXIOM_JOB_SANDBOX=required` makes the runner refuse to start without the full sandbox.
- `AXIOM_JOB_CGROUP=required` makes a Linux runner refuse to start without a delegated cgroup for per-job memory limits (ADR-018).
- Production runners ([ADR-026](docs/adr/ADR-026-job-execution-hardening.md), guide [docs/deployment/runner.md](docs/deployment/runner.md)): server mode requires `AXIOM_JOB_SANDBOX=required` and `AXIOM_JOB_CGROUP=required`. A seccomp filter stops jobs creating processes (fork bombs), namespaces or non-IP sockets. Each job gets memory, task, CPU and disk limits (`AXIOM_JOB_MAX_TASKS`, `AXIOM_JOB_CPUS`, `AXIOM_JOB_DISK_MB`), and one project gets at most `AXIOM_MAX_JOBS_PER_PROJECT` running jobs per pool. `deploy/runner/` has a systemd unit per pool, a provisioning script and an nftables example. `axiom-runner --check` verifies the host.
- Projects can be put in separate worker pools. Run one runner per pool, ideally as its own OS user with its own `AXIOM_HOME`:

```powershell
uv run axiom-admin set-pool <project id> secure   # audited; moves the project's queued jobs
uv run axiom-admin pools                          # pools, projects and queued jobs
$env:AXIOM_WORKER_POOL="secure"; $env:AXIOM_JOB_SANDBOX="required"; uv run axiom-runner
```

### Database and API connections (P8.4)

The **Connections** page loads data from PostgreSQL, SQL Server or a JSON REST API into datasets, without uploading files. Design: [ADR-016](docs/adr/ADR-016-read-only-connectors-secrets.md).

- Each load creates a new dataset version. A load that finds no changes creates none, so running it twice is harmless.
- **Full** loads take everything. **Incremental** loads read rows from the last watermark (for example `updated_at`) on and merge them by key. They do not see rows deleted in the source; run a full load to drop those.
- Column changes: new columns are accepted by default; removed or retyped columns fail the load with a report. The "strict" setting fails on any change.
- Passwords and tokens are stored encrypted. Axiom never shows them again; only the runner reads them, for the job that needs them.
  - The key is `AXIOM_SECRETS_KEY`, or a key file created in `AXIOM_HOME/secrets/connector_key`.
  - Keep a copy of the key apart from your backups. Without it, stored secrets cannot be read and must be entered again.
- Use a database login that may only read. Axiom runs only catalogue queries and generated `SELECT`s, and PostgreSQL sessions are read-only. SQL Server does not enforce read-only sessions, so the login is the control there.
- Only project owners can add secrets and connections. Editors can check connections and run loads.
- REST sources: HTTPS GET with JSON answers; redirects are never followed; pagination by link header, cursor, page or offset.
- Server mode refuses private, loopback and cloud-metadata addresses unless `AXIOM_CONNECTOR_ALLOWED_HOSTS` lists them. Local mode allows private addresses but never cloud metadata or Axiom's own services.

The connector tests need two more test containers. The SQL Server image is Microsoft's Developer edition, used for tests only under its licence terms:

```powershell
docker compose -f deploy/test/compose.yaml up -d --wait source-postgres sqlserver
$env:AXIOM_TEST_SERVICES="1"; uv run pytest tests/integration/test_connectors_sql.py
```

### Monitoring, signed outputs and load tests (P8.5)

Design: [ADR-017](docs/adr/ADR-017-observability-signing-load.md) and [ADR-027](docs/adr/ADR-027-production-observability.md). Operations guide with alerts and response procedures: [docs/operations/observability.md](docs/operations/observability.md). Running a team deployment: [server deployment review](docs/deployment/server-review.md).

- **Logs:** one JSON object per line in server mode (`AXIOM_LOG_FORMAT`), with `request_id`, `trace_id` (shared by a request and the jobs it queued), `project_id`, `job_id` and `run_id`. Logs never include data values, SQL text, tokens or exception messages.
- **Health:** `GET /api/v1/live` checks only the process. `GET /api/v1/ready` answers 503 with the names of the failed checks (database, schema version, object store, signing key), with each dependency's latency. Checks run in parallel with a timeout (`AXIOM_READY_TIMEOUT_S`).
- **Metrics:** `GET /api/v1/metrics` serves Prometheus text: request rates and latencies by route template, auth failures, sessions, database latency and pool use, object-store failures, queue age and delay, job failures and retries, runners and their slots, backups, audit verification, dependency health and process CPU, memory and restarts.
  - `deploy/monitoring/` has a Prometheus scrape example, alert rules with unit tests, an Alertmanager example and a Grafana dashboard. `scripts/check-monitoring.sh` validates them.
  - It needs `Authorization: Bearer $AXIOM_METRICS_TOKEN`.
  - Without the token it answers 404.
- **Signatures:** report renders, workflow export zips and backups are signed with the deployment's Ed25519 key (`AXIOM_SIGNING_KEY`, or a key file created in `AXIOM_HOME/secrets/`). Anyone with the public key can check them:

```powershell
uv run axiom-admin signing-key                                    # public key to share
uv run axiom-admin verify export.zip                              # workflow export or backup
uv run axiom-admin verify report.html --signature report.html.sig.json --public-key <key>
```

  - Get the `.sig.json` file from `GET /api/v1/artifacts/{id}/signature`.
  - `GET /api/v1/report-renders/{id}/verify` also checks the signatures of the render's three files.
  - A signature shows that this deployment produced the exact bytes. It does not show that the content is correct.
- **Load test:** simulated signed-in users against real API and runner processes on PostgreSQL + S3:

```powershell
docker compose -f deploy/test/compose.yaml up -d --wait postgres s3
uv run python scripts/load_test.py --users 10 --users 25 --users 50 --duration 120 --runners 4
```

### Demo data (synthetic)

```powershell
corepack pnpm demo:seed         # examples/data/orders_1000.csv (seed 42)
```

Small golden fixtures with hand-derived expected values: `tests/fixtures/` (e.g. `orders_golden.csv`).

## Verification commands

| Command | Checks |
|---|---|
| `corepack pnpm check:py` | Ruff lint, Ruff format check, mypy (strict: `axiom_engine`, `axiom_api`, `axiom_runner`), pytest |
| `corepack pnpm check:types` | OpenAPI → TypeScript drift check (regenerate with `pnpm gen:types`) |
| `corepack pnpm lint` / `typecheck` / `test` / `build` | ESLint (incl. jsx-a11y), `tsc --noEmit`, Vitest, Next.js production build |
| `corepack pnpm test:e2e` | Playwright journey against the real launcher in a throwaway workspace (ports 8012/3012); also scans pages for accessibility problems (axe-core) |
| `uv run python scripts/benchmark.py --rows 100000 --rows 1000000` | engine import + profile timing and peak memory |
| `uv run python scripts/benchmark_api.py --rows 100000 --rows 1000000` | end-to-end upload → import job → profile job timing |
| `uv run python scripts/benchmark_stats.py [--scenario NAME]` | statistical methods (P3) timing and peak memory on synthetic data |
| `uv run python scripts/benchmark_ml.py [--scenario NAME]` | model training (P4) timing and peak memory on synthetic data |
| `node scripts/benchmark_ui.mjs` (after `corepack pnpm build`) | load time and JavaScript size of every page |
| `corepack pnpm release`, then `uv run python scripts/release_smoke.py dist/<archive>.zip` | build the release archive; install, use, back up and restore from it |

Individual Python tools: `uv run ruff check .`, `uv run ruff format --check .`, `uv run mypy`, `uv run pytest`.

## Architecture

```text
Browser ──same-origin──> Next.js UI + BFF (/api/axiom/*, holds service token)
                              │  Bearer token, loopback only
                              ▼
                        FastAPI /api/v1 ──> SQLite metadata (WAL) + durable job queue
                              │                        ▲
                              ▼                        │ claim / heartbeat / finish
                  content-addressed blobs  <──── runner ──> axiom_engine (DuckDB per run)
```

- `packages/engine` — `axiom_engine`: contracts, storage, CSV ingestion, profiling. No web framework.
- `apps/api` — `axiom_api`: routes, auth, persistence, Alembic migrations, job lifecycle.
- `apps/runner` — `axiom_runner`: executes jobs with the shared engine.
- `packages/cli` — `axiom_cli`: `axiom validate|run|export-sql` using the engine only.
- `apps/web` — Next.js UI and BFF; types generated from the API's OpenAPI schema.

Decisions: [ADR-001 architecture](docs/adr/ADR-001-architecture.md), [ADR-002 upload & CSV import](docs/adr/ADR-002-upload-and-csv-import.md), [ADR-003 toolchain](docs/adr/ADR-003-toolchain.md), [ADR-004 formats, quality, exports](docs/adr/ADR-004-formats-quality-exports.md), [ADR-005 workflows, SQL, CLI](docs/adr/ADR-005-workflows-sql-cli.md). Security: [local threat model](docs/security/local-threat-model.md).

## Security notes

Services bind to `127.0.0.1` only. The API requires a locally generated token (stored in `AXIOM_HOME/secrets/`), held only by the server-side BFF; browser mutations require same-origin + CSRF header. Local mode is single-user, not a multi-user security boundary. Imported data never leaves your machine. Server mode has its own [threat model](docs/security/multi-user-threat-model.md).

## License

Licensed under the [Apache License 2.0](LICENSE) (see also [NOTICE](NOTICE)). Third-party dependencies keep their own licenses; see [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md). The repository is private; open-source licensing and public publication are separate decisions.
