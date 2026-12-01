# Build.md — Axiom Data Studio

**Version:** 1.0 | **Status:** implementation specification, not implemented features

**Product:** Axiom Data Studio — engineer, explore, understand, predict, optimize and operationalize data.

**Audience:** Claude Code, maintainers, contributors, product owner. Read `AGENTS.md` first.

## 1. Product vision and scope

Build an industry-agnostic, local-first analytical workbench combining data engineering, visual analytical workflows, statistical research, machine learning, causal analysis, qualitative research, optimization and reporting. Use existing libraries for reliable mathematics; engineer the integration, orchestration, workflow compiler, evidence model and UX ourselves. Axiom is not a clone of a proprietary product. Study KNIME (visual nodes), Dataiku (data science workflows), SPSS (statistical interfaces), MAXQDA (qualitative coding), and Jupyter (reproducibility) as design references only.

Three user modes share one execution engine: **Guided** (method selection wizards), **Workflow** (typed visual DAG), and **Developer** (SQL, exported Python/notebooks, CLI and later SDK). No programming is required for guided operations. Users can inspect, reproduce, revise, share and rerun analytical work. AI is optional; the core runs without an LLM.

### Primary personas and jobs

| Persona | Outcome |
|---|---|
| Technical/operations analyst | analyze faults, downtime, reliability, maintenance effectiveness and resource allocation |
| Commercial analyst | reconcile transactions, diagnose revenue changes, segment customers, forecast demand |
| Finance analyst | budget variance, sensitivity, scenario analysis and reconciliation |
| Researcher | clean survey responses, test hypotheses, evaluate interventions, code transcripts |
| Data engineer | ingest, transform, validate, publish, schedule and audit datasets |
| Data scientist | explore, train, evaluate, register and reproduce models |
| Management | review evidence, compare scenarios and approve decisions |

### Analysis capability map (target, not first release)

| Family | Methods | Output |
|---|---|---|
| Descriptive | aggregates, cross-tabs, trends, KPI definitions, cohort summaries | tables, charts, measures |
| Diagnostic | variance decomposition, segment contributions, correlations, anomaly flags, drilldown | ranked drivers with evidence; not causal conclusions |
| Exploratory | schema/type discovery, nulls, duplicates, distributions, outliers, associations | dataset profile, quality report, exploration history |
| Inferential | Welch/paired t, Mann-Whitney, chi-square/Fisher, ANOVA, regression, effect sizes, intervals, multiplicity correction | statistical result and assumptions |
| Predictive | regression, classification, clustering, time series, explainability and backtesting | evaluation, predictions, model card |
| Causal | user-authored DAG, backdoor identification, adjustment, ATE, difference-in-differences, sensitivity/refutation | conditional effects or not-identified status |
| Mechanistic | explicit stock-flow equations, ODEs, parameter estimation, simulation, sensitivity | calibrated model, trajectories, residuals and uncertainty |
| Qualitative | documents, manual codes, codebook, themes, memos, evidence spans, coding matrix and mixed-method joins | traceable findings and evidence |
| Prescriptive | LP/MILP, scenario modeling, Monte Carlo, constraints, resource allocation | feasible decisions, trade-offs and solver diagnostics |

## 2. Product boundaries and release strategy

- **First playable release (P0–P1):** project/dataset catalog, CSV/XLSX/Parquet import, immutable snapshots, profile/preview, basic EDA and data quality, local persistence, reproducible export of results. No AI, no arbitrary SQL or Python, no external services required.
- **Core MVP (P0–P3):** first release plus visual pipeline builder, constrained SQL workspace, transformation/quality/lineage and inferential methods, diagnostic dashboard and results export.
- **Advanced release (P4–P7):** predictive/causal/mechanistic/qualitative/prescriptive, compiler, scheduling, reporting and optional AI. Each gate independently testable.
- **Enterprise release (P8):** only after core stability; self-hosted API, auth/RBAC, PostgreSQL metadata, isolated workers, object store, external connectors, multi-user security, observability, operational model deployment.
- Deferred: streaming/Kafka, Spark, Kubernetes, distributed execution, live collaborative editing, unrestricted notebooks, custom plugin marketplace and full R execution. Adopt only with benchmarks, architectural decision records (ADRs) and owner approval.
- Desktop: browser-based local app initially; optional Tauri launcher/packaging after stable startup/shutdown. Do not require a Rust toolchain during P0/P1.
- No real company data in repo or fixtures. Use synthetic, deterministic examples; local imported data remains private.

## 3. Architecture and selected stack

```mermaid
flowchart LR
    U[Browser UI / CLI] --> API[FastAPI / typed API]
    API --> M[(SQLite metadata)]
    API --> S[Local artifact store]
    API --> Q[Durable job queue in SQLite]
    Q --> W[Single local runner]
    W --> E[Independent analytical engine]
    E --> D[Per-run DuckDB + Polars + Arrow]
    E --> A[Stats / ML / causal / optimization adapters]
    E --> S
    W --> M
    API --> C[Compiler / export]
    C --> S
    AI[Optional constrained copilot] --> API
```

| Layer | Default choice | Adoption |
|---|---|---|
| Web UI | Next.js App Router, TypeScript, Tailwind, accessible component primitives | P0 |
| Tables/charts/state | TanStack Table/Query, Apache ECharts | P1 |
| Graph editor | React Flow (@xyflow/react); no execution logic in graph widget | P2 |
| API/schema | Python 3.11, FastAPI, Pydantic v2, OpenAPI-generated TS client/types | P0 |
| Metadata | SQLAlchemy 2 + Alembic + SQLite WAL; PostgreSQL later | P0 |
| Storage | local filesystem immutable Parquet, JSON, content digests; S3-compatible adapter later | P1 |
| Analytical engine | DuckDB, Polars, PyArrow; openpyxl for XLSX; Pandas at library boundary only | P1 |
| Queue | durable SQLite state + one runner + bounded task subprocess where required | P0/P1 |
| Data contracts | native schema rules; optional Pandera adapter after clear need | P2 |
| SQL validation | SQLGlot AST + restricted DuckDB runtime; not a public sandbox | P2 |
| Statistics | SciPy, Statsmodels | P3 |
| ML/forecasting | scikit-learn, Statsmodels; optional XGBoost/StatsForecast after baseline | P4 |
| Causal/mechanistic | DoWhy, Statsmodels, SciPy solve_ivp/optimization; EconML optional | P5 |
| Qualitative | native coding store, safe text/CSV import, optional spaCy/BERTopic | P5 |
| Prescriptive | SciPy linprog/milp, OR-Tools or approved solver adapter | P6 |
| Compilation | versioned graph IR + Python SDK, nbformat, SQL emitter, CLI | P2/P7 |
| Scheduling/ML registry | native persistent schedules/model records; MLflow/Dagster/dbt adapters only if justified | P4/P7/P8 |
| AI | provider-neutral tool calling; OpenAI/Anthropic/Ollama optional | P7 |
| Tests/CI | pytest, Ruff, mypy, Vitest, Playwright, GitHub Actions | P0 onward |

Use open-source core dependencies with reviewed licenses. Verify actual available runtimes and library versions; pin via `uv.lock` and `pnpm-lock.yaml`. Prefer a smaller compatible stack over unnecessary integration dependencies. Use feature-specific extras (`stats`, `ml`, `causal`, `optimization`, `ai`) as necessary; missing extras produce a clear install message, not a crash or fake result.

### 3.1 Monorepo

```text
axiom/
  AGENTS.md
  Build.md
  README.md
  .env.example
  .gitignore
  pyproject.toml            # uv workspace / tool settings
  uv.lock
  package.json              # root dev and verification commands
  pnpm-workspace.yaml
  pnpm-lock.yaml
  apps/
    web/                    # Next.js UI, BFF proxy, generated API types
    api/                    # routes, local session/auth, repositories, migrations
    runner/                 # job claim, heartbeat, execution, cancellation, recovery
  packages/
    engine/                 # importable axiom_engine; no web framework dependency
      src/axiom_engine/
        contracts/          # typed ports, datasets, workflows, result envelopes
        storage/            # artifact interfaces + local implementation
        ingestion/
        profiling/
        transforms/
        quality/
        execution/          # graph planner, node registry, runtime, cache
        analytics/          # descriptive, diagnostic, inference, ML, causal, etc.
        compiler/
    cli/                    # importable CLI using engine/API as appropriate
  scripts/                  # cross-platform launcher, seed, type generation
  tests/                    # unit, integration, security, golden, performance, E2E
  examples/                 # synthetic generators, portable example workflows
  docs/
    PROGRESS.md             # gate status, actual checks, limitations, next slice
    adr/
    methods/                # formulas, requirements, interpretation, references
    security/
  .github/workflows/
  .axiom/                   # local generated data, ignored; configurable outside repo
```

Only create meaningful folders as features are implemented. Python apps/packages each have installable package boundaries and workspace configuration. Dependency direction: web -> API contract; API/runner/CLI -> engine; engine -> library adapters/storage interfaces. Engine cannot import API, web or runner. Avoid cyclic dependencies. Local BFF proxies typed requests; browser never receives the service secret.

### 3.2 Runtime and storage

- Local launcher starts API (127.0.0.1:8000), runner and UI (127.0.0.1:3000), supervises shutdown; configurable ports. Development can start services separately with documented PowerShell commands. BFF holds generated local service token server-side; API requires token except minimal health. UI verifies host/origin on mutations and uses same-origin session/CSRF safeguards. No permissive public binds or wildcard credentials.
- `AXIOM_HOME` defaults to ignored `.axiom` for development; installed release uses per-user app-data directory. Never use uploaded names as paths. Logical structure: `metadata.sqlite`, `blobs/sha256/...`, `staging/<job_id>/`, `runs/<run_id>/`, `exports/`, `logs/`. Store relative references and IDs in metadata.
- Raw upload and normalized Parquet snapshot each hashed; immutable dataset version references both, schema, row count, import settings and source digest. Commit artifact via staging -> atomic rename -> metadata transaction; reconcile orphaned files after crashes. Never expose incomplete artifacts as successful outputs. Validate checksums on portable import/export.
- Use Arrow batch/Polars lazy/DuckDB streaming when possible. Profile/query off request event loop via durable jobs; preview bounded. DuckDB connection per run or bounded preview/query context, no cross-process writable shared DB. Explicit thread/memory/temp-file bounds; avoid unbounded full table materialization. Algorithms requiring in-memory input use explicit row/byte limits and honest refusal/sampling.
- SQLite WAL local disk, foreign keys, busy timeout, Alembic migration; short transactions, no large data payloads. Runner atomically claims queued jobs, records lease + heartbeat, supports cooperative cancellation and kills isolated subprocesses for hard timeout when implemented. On restart, stale running jobs become `interrupted`; retry creates a new run linked to original. Do not pretend cancelled work stopped before confirmation.
- Defaults (initial, configurable and benchmarked): 100 MiB compressed/source upload max, 500 MiB expanded limit for supported XLSX containers, 1,000 preview rows max (default 100), 5,000 result rows for interactive query preview, 2 GiB DuckDB memory target where feasible, 120s query timeout, one heavy run. Distinguish these defaults from guaranteed process-wide limits; document hard isolation limitations on Windows. Enforce actual measured memory/time budgets with process supervision where applicable. No blanket claim of billion-row support.

## 4. Domain model and contracts

Persist normalized records with UUIDs, UTC timestamps, migrations, foreign keys and appropriate indexes. Project owns datasets/workflows/runs. Enforce ownership boundaries even in local mode. Use immutable versions and soft deletion/archive by default; garbage collection only after reference checks and explicit approval.

| Entity | Important fields |
|---|---|
| Project | id, name, description, created_at, archived_at |
| Source | id, project_id, kind, sanitized locator/config, secret_ref (future), import settings |
| Dataset | id, project_id, name, source_id, latest_version_id |
| DatasetVersion | id, dataset_id, parent_version_id, raw_artifact_id, normalized_artifact_id, digest, schema_json, row_count, import options, created_at |
| Artifact | id, digest, kind, mime, relative locator, byte_size, schema_version, created_at |
| Profile/QualityReport | id, dataset_version_id, method/config, exact/sample metadata, artifact_id, warnings |
| Workflow | id, project_id, name, latest_revision_id |
| WorkflowRevision | id, workflow_id, version, immutable graph_json, graph_digest, created_at |
| Run | id, project_id, revision_id nullable for one-off operation, status, input manifest, environment, seed, retry_of, timestamps, error_code |
| NodeRun | id, run_id, node_id, node_type/version, status, resolved config, cache key, inputs/outputs, diagnostics |
| LineageEdge | input_artifact_id, output_artifact_id, node_run_id, relation |
| Job | id, run_id, kind, state, attempt, lease, heartbeat, cancel_requested, safe error |
| ModelVersion (P4) | id, training_run_id, artifact_id, features, split manifest, metrics, model card, environment |
| Codebook/Document/Annotation (P5) | versioned codebook; document artifact; span offsets, evidence, human/model origin, review status |
| Scenario/Decision (P6) | assumptions, objective, constraints, evidence run, status, selected outcome |
| Schedule/Report (P7) | revision/version, timezone, input resolution policy, trigger, export artifact, last run |

### 4.1 Workflow intermediate representation (IR)

A versioned, serializable, typed DAG. Each node has stable ID/type/version, validated config, named input/output ports; edges reference exact ports. UI coordinates separate from executable graph hash. Source nodes refer to immutable versions for a run; latest-version policies resolved once at run submission. Graph must be acyclic, validate required inputs and types, reject unknown nodes, incompatible ports, bad parameter references and cross-project artifacts. No free-form Python evaluation.

Example (illustrative exact shape; implement Pydantic schemas and test migration):

```json
{
  "schema_version": 1,
  "name": "Revenue quality and profile",
  "nodes": [
    {"id":"source","type":"dataset.source","version":1,"config":{"dataset_version_id":"<uuid>"}},
    {"id":"clean","type":"transform.filter","version":1,"config":{"predicates":[{"column":"amount","op":"gte","value":0}],"combine":"and"}},
    {"id":"profile","type":"analysis.profile","version":1,"config":{"mode":"exact"}}
  ],
  "edges": [
    {"from_node":"source","from_port":"table","to_node":"clean","to_port":"table"},
    {"from_node":"clean","from_port":"table","to_node":"profile","to_port":"table"}
  ]
}
```

Port types: `table`, `profile`, `quality_report`, `statistical_result`, `model`, `predictions`, `causal_result`, `document_collection`, `annotations`, `scenario_result`, `optimization_result`, `chart_spec`, `report`. Version schema per artifact type. Define node `describe`, `validate`, `execute`, `estimate_resources`, and `export` (supported modes only). Registry maps stable type/version to implementation and JSON schema; built-in nodes only until signed/trusted SDK policy exists.

Planner: deterministic topological order, branch handling, fail-fast initial policy, skipped descendants on failure, run-level manifest. Cache only deterministic, side-effect-free nodes using canonical normalized config, input hashes, method/node version, engine/dependency fingerprint, seed and relevant environment; verify artifact still exists. Side-effect/export nodes never cached. Cancellation prevents new downstream work; upstream committed artifacts remain available but run status reflects failure/cancellation. Logs show node duration, input/output counts, warnings and error IDs; no sensitive rows.

### 4.2 Analysis result envelope

Use the same logical structure for every method. Return actual typed fields; references to full tables/plots as artifacts, no huge JSON payload. Missing/undefined metric = null plus reason. Numerical computation is always performed by the engine.

```json
{
  "schema_version": 1,
  "run_id": "<uuid>",
  "method": {"id":"stats.welch_t","version":1,"library":"scipy","library_version":"<resolved>"},
  "status": "succeeded",
  "inputs": [{"dataset_version_id":"<uuid>","artifact_digest":"<sha256>"}],
  "parameters": {"alpha":0.05,"alternative":"two-sided","missing_policy":"exclude"},
  "population": {"n_total":null,"n_used":null,"n_excluded":null},
  "metrics": [],
  "diagnostics": [],
  "assumptions": [],
  "warnings": [],
  "limitations": [],
  "artifacts": [],
  "provenance": {"seed":null,"environment_hash":"<sha256>","node_run_id":"<uuid>"}
}
```

This is schema illustration, not an example result. Define metric records with name, value, unit, interval, method and undefined reason where relevant. Define semantic statuses (`invalid_input`, `assumption_warning`, `not_identified`, `infeasible`, etc.) separately from job lifecycle (`queued`, `running`, `succeeded`, `failed`, `cancelled`, `interrupted`). A computed infeasibility can be a successful job but never an optimal recommendation.

### 4.3 API conventions and minimum endpoints

Version prefix `/api/v1`, JSON except multipart upload/download, schema generated from API and checked for drift. Common error envelope `{code,message,request_id,details}`; safe details only. Paginated list/preview; IDs validated and project-scoped. Long-running POST returns 202 plus job/run ID; poll status/events initially. SSE optional. Idempotency key or documented duplicate handling for long operations. No side effects via GET.

| Endpoint (prefix omitted) | Phase | Purpose |
|---|---|---|
| GET /health | P0 | minimal liveness/readiness, no secrets |
| GET/POST /projects; GET /projects/{id} | P0 | create/list/open |
| POST /projects/{id}/datasets/import | P1 | validate multipart, enqueue import/profile |
| GET /projects/{id}/datasets | P1 | catalog |
| GET /datasets/{id}/versions | P1 | immutable history |
| GET /dataset-versions/{id}/schema; /preview; /profile | P1 | bounded, typed data/result views |
| POST /dataset-versions/{id}/profile-runs | P1 | rerun profile with explicit config |
| GET /jobs/{id}; POST /jobs/{id}/cancel | P0/P1 | lifecycle and cancellation |
| GET /runs/{id}; GET /artifacts/{id}/download | P1 | evidence and export |
| GET /node-types | P2 | versioned node registry/schema |
| GET/POST /projects/{id}/workflows; POST /workflows/{id}/revisions | P2 | workflow catalog and immutable saves |
| POST /workflow-revisions/{id}/validate; /runs | P2 | validate/execute |
| GET /runs/{id}/nodes; GET /dataset-versions/{id}/lineage | P2 | node outputs and provenance |
| POST /projects/{id}/query-runs | P2 | bounded read-only SQL |
| POST /projects/{id}/analysis-runs | P3+ | same registered analytical nodes as workflows |
| GET /projects/{id}/models | P4 | registry |
| POST /projects/{id}/documents; /annotations | P5 | qualitative workflow |
| POST /workflow-revisions/{id}/exports | P7 | Python/SQL/notebook/bundle |

Exact request/response types and OpenAPI paths finalized in code; document changes in ADRs. Provide `Retry-After` or reasonable polling backoff. No endpoint advertises capability before implementation.

## 5. UX and product identity

Brand: Axiom Data Studio, sober enterprise workbench. Neutral slate/ink palette, teal/blue accents, light/dark support; accessible contrast, labels and typography. Desktop-first, usable at smaller widths. Avoid generic AI dashboard design, decorative metrics, excessive gradients, fake charts, sidebar clutter and placeholder notifications.

Workspace navigation: Projects, Data Catalog, Explore, Workflows, SQL, Statistics, ML, Causal & Mechanistic, Qualitative, Decision Lab, Reports, Settings. Only implemented routes active. Left nav, top project/version context, main canvas, right inspector (as appropriate), bottom run/log panel. Common elements: dataset selector, schema/preview, method config, evidence/results tabs, diagnostics, lineage and export. Charts have axes, units, counts, tooltips and accessible tables; distinguish missing from zero. Data grid virtualized/paginated; sorting/filtering server-side for full data, explicitly label sampled previews.

First-run UX: create project -> import synthetic or user file -> choose sheet/delimiter and confirm inferred schema -> view dataset table -> explore profile -> export real results. Display import warnings, parse failures and exclusions, no silent row loss. Show progress and actual job state, actionable errors, empty states and retry. Auto-saved draft workflows separate from immutable revision on run. Confirm destructive actions.

## 6. Phase gates and acceptance criteria

Implement one slice at a time. Each gate requires code, tests, run commands, docs and actual results in `docs/PROGRESS.md`. Future phase detail is a target, not permission to scaffold disconnected features now. Tests must use independent expected values or verified reference calculations. No completion by visual inspection alone.

### P0 — Foundation and development environment

- [P0.1] Inspect environment; choose compatible versions, initialize monorepo, lockfiles, scripts, .gitignore, .env.example, README, ADR-001 (architecture), progress log.
- [P0.2] Implement FastAPI health, typed project create/list/get, SQLite migrations/repository, persistent local auth and BFF protections; root dev launcher with graceful shutdown. Implement job schema/state transition primitives, worker claim/heartbeat/recovery tests; no fake executing job.
- [P0.3] Next.js real project list/create/open, navigation limited to working features, accessible error/loading states; generated types and type-drift check.
- [P0.4] Set up test/lint/typecheck/build commands, CI (Linux + Windows smoke), E2E skeleton with real project journey, deterministic fixture generation framework.

**Gate:** fresh documented setup starts UI/API/runner on loopback, real project creation persists across restart, health and project endpoints work, invalid IDs/requests and unauthenticated API access rejected, browser UI uses real API, no secret in browser bundle, migrations/test commands pass or blockers explicitly recorded. If toolchain unavailable, provide actionable instructions and report P0 incomplete; don't claim execution.

### P1 — Data ingestion, catalog, quality and automated EDA

- [P1.1] File upload with streaming limit/checksum/staging, CSV delimiters/encoding, XLSX sheet selection (no macro execution, formulas cached values only with warning), Parquet; safe file parsing and explicit schema preview/override. Reject unsupported/encrypted files; cap expanded XLSX size; no external link resolution. Preserve original raw bytes and row rejection evidence.
- [P1.2] Create immutable Parquet snapshots, typed schema including logical type and units if provided, dataset version history, metadata and checksum, job status and restart behavior. Import validation and profiling jobs use shared engine.
- [P1.3] Catalog and paginated preview. Basic exact profiles: rows/columns, type, null count/rate, distinct count, duplicates, numeric min/max/mean/std/quantiles (state method and sample variance convention), categorical frequency, datetime extent, invalid/NaN/inf separately. Histograms, box plots, scatter/correlation (Pearson with paired n, constant handling), frequency chart. Configurable sample mode for expensive methods with explicit metadata; no hidden sampling. Initial data quality: not-null, uniqueness and type/range checks, issue counts and capped evidence.
- [P1.4] Export profile/quality as JSON/CSV plus simple HTML summary; downloadable normalized Parquet. Persist reports and link to version and run. Reopen existing data after restart. Bound chart payloads and table previews.

**Gate:** import each supported format using equivalent fixtures; handle Unicode, quoted CSV, nulls, duplicate keys, malformed rows, invalid dates and large/unsafe input. Verify row count, exact null/distinct/duplicate count and known statistics with golden fixtures; no source mutation. Compare equivalent versions/exports by schema and content, not byte identity alone. UI create -> import -> profile -> download works and persists. Report actual benchmark on generated 100k and 1M narrow rows (machine/spec/elapsed/peak memory); provisional target 100k x 10 CSV import+basic exact profile under 15s on 4-core/16GB SSD, 1M rows completes without OOM within configured limits. Do not claim target achieved without measuring; tune or disclose failure.

### P2 — Visual workflows, transformations, SQL and lineage

- [P2.1] IR contracts, graph validation, typed node registry, deterministic executor, versioned graph persistence, dependency and cancellation handling, cache and provenance. CLI can validate/run a graph against explicit workspace inputs.
- [P2.2] Register nodes: source, select/drop/rename/cast, filter with typed predicates, missing-data treatment, deduplicate, join, union, derive (safe expression AST), group/aggregate, sort, validation, profile, export. Show schema and row count changes; join cardinality validation, unmatched rows, key/null policy; warn/fail on unintended many-to-many; no destructive source mutation. Handle date/currency units. Quality gates can stop downstream on threshold.
- [P2.3] React Flow drag/drop nodes, typed ports, inspector from schema, validate/save/run, progress/logs, output preview and lineage. Use shared analytical engine with UI and CLI.
- [P2.4] SQL workspace: exactly one SELECT/CTE, positive AST allowlist and relation/function allowlists. Load only selected approved snapshot relations into a dedicated query context using trusted code before lock-down; disable external access, extension autoload/install and configuration changes before executing user SQL. Limit resources/results/time, prevent arbitrary file/network access; use subprocess isolation and fail-closed policies. No query access to metadata/secrets/system tables, writes, attachments, macros or external table functions. Reject unsupported AST forms rather than broaden permission. Do not expose on public service.
- [P2.5] Portable graph manifest and CLI replay; initial SQL emitter only for explicitly supported relational node subset. Unsupported node exports fail clearly; never fake a full SQL translation.

**Gate:** synthetic orders/customers join -> validated aggregate -> export gives independently expected totals, cache replay works, invalid graph/cycles/type mismatch rejected, many-to-many detected, dataset versions pinned, failed node prevents descendants, cancellation/restart tested. SQL malicious file read/multi-statement/extension/metadata attempts blocked; legitimate bounded SELECT succeeds. UI and CLI results agree for same revision/input. Lineage connects source to outputs.

### P3 — Descriptive, diagnostic and inferential analysis

- [P3.1] KPI definition with numerator/denominator/unit/grain, pivot/cross-tab, trend and segment decomposition (additive reconciles exactly; ratio metrics separate volume/mix/rate or disclose method). Outlier flags (IQR/z-score with limitations), correlations and drilldown. Ranking is associational, not automatically causal.
- [P3.2] Guided test selector + user override with assumptions: Welch t, paired t, Mann-Whitney, chi-square/Fisher, one-way ANOVA, Pearson/Spearman, OLS and logistic regression; add others only after validation. Validate grouping, pairing, minimum sample, constant data, expected cells, independence and model rank; show relevant diagnostics. Define null/alternative, alpha, two/one-sided, effect sizes and CIs where supported, missing policy and multiple testing correction (Holm/BH with stated use). Regression residuals, heteroskedasticity warnings, robust SE option and intervals. No forced method based solely on normality p-value.
- [P3.3] Consistent result cards/tables with evidence, assumptions, warnings, charts, plain-language interpretation and methods documentation. Results are registered nodes and reproducible from saved configs.

**Gate:** compare tests/regression against independently computed small datasets or published reference values with tolerances; cover edge cases (ties, n too small, constant, collinear, missing, zero denominators, paired mismatch). Verify additive KPI decomposition reconciles; test non-significant result interpretation. UI and workflow results identical. No numbers generated by AI.

### P4 — Predictive analytics and model lifecycle

- [P4.1] Guided regression/classification/clustering with scikit-learn pipelines: baseline, linear/logistic and tree-based model; typed feature/target selections, excluded identifiers/leakage flags, categorical and missing handling. Train/validation/test split strategy (random/stratified/group/time) and preprocessing fit within training folds. Record folds, seed, tuning scope and holdout separation.
- [P4.2] Metrics: MAE/RMSE/R2; precision/recall/F1/ROC-AUC where defined, confusion matrix, class imbalance, thresholds; clustering silhouette and caveats. Model explainability via validated coefficients/permutation importance on holdout. Model card with purpose, training data lineage, metrics, limitations. Store only trusted locally generated model artifacts; no untrusted serialized model imports. Record version/environment; inference validates feature schema.
- [P4.3] Forecasting: naive/seasonal naive baseline, exponential smoothing or ARIMA, timestamp frequency/gaps, horizon, rolling-origin backtest, MAE/RMSE and interval methodology. Distinguish historical fitted values from held-out forecasts; no random split of temporal data.

**Gate:** synthetic regression/classification and seasonal series yield reproducible held-out metrics, baseline comparisons and prediction artifacts; automated leakage check demonstrates preprocessing fitted only on training, grouped/time split correctness; model reload in same locked environment reproduces predictions. Invalid target/no classes, unknown categories and missing features handled.

### P5 — Causal, mechanistic and qualitative analysis

Split into separately shippable P5A/P5B/P5C; do not couple libraries unnecessarily.

- [P5A] Causal workspace: user-authored directed acyclic graph, treatment/outcome/covariates, estimand (initial ATE), confirm causal assumptions, identify with DoWhy, estimate via approved adjustment (linear regression or propensity weighting), overlap/balance diagnostics, uncertainty and refutation/sensitivity. Return not-identified when no supported identification strategy; no automatic proof. Add difference-in-differences with explicit groups/time, parallel trend diagnostics and caveats. No naive conditioning on mediators/colliders; DAG is user-reviewed, not AI-certified.
- [P5B] Mechanistic lab: curated stock-flow/ODE templates with explicit equations (no eval), units, parameter bounds, initial conditions, solver/tolerance, fit to observations, holdout trajectories, sensitivity. Distinguish structural assumptions from empirical estimates. Start with simple inventory stock-flow and first-order decay or equipment degradation; add general model language later with safe typed parser.
- [P5C] Qualitative workspace: text/CSV transcript ingestion, source/document IDs, immutable versions, manual highlight and code, hierarchical codebook with revisions, analyst memos, traceable exact evidence spans, code co-occurrence matrix and cross-tab by respondent demographics. Optional machine suggestions only with consent; human review/approval. Export codebook/annotations and evidence references. Later safe PDF/DOCX extraction, topic models, multi-coder agreement with defined units and applicability. Mixed methods link coded summaries to structured data via explicit join keys with missing matches.

**Gate:** causal simulated confounded treatment data with known ground truth returns estimate within predeclared tolerance and reports assumptions; non-identifiable graph yields no effect estimate; randomized fixture and DiD known effect tested. Mechanistic analytic first-order solution matches numerical simulation within tolerance, unit/bound errors rejected. Qualitative code spans resolve to exact original immutable text, codebook revisions preserve history, exports match annotations; suggestions never appear as approved codes. Mixed-method join checked.

### P6 — Prescriptive analytics and scenario engine

- [P6.1] Define structured objective (min/max), variables (continuous/integer/binary), coefficients, constraints, units and evidence references. LP/MILP solver adapter, resource allocation, scheduling/transportation templates. Solver status, incumbent vs optimum, bound/gap where available, runtime, constraint residuals and feasibility validation. Never return infeasible vector as recommendation.
- [P6.2] Scenario manager, deterministic and Monte Carlo simulations with explicit distributions, correlations if supported, random seed, sensitivity and comparison. Model uncertainty, user-provided assumptions and trade-offs; no guaranteed future benefits. Scenario inputs and results immutable/versioned.
- [P6.3] Decision brief: problem, objective, constraints, assumptions, best feasible option, alternatives, risks, evidence, approval status. No automatic external execution.

**Gate:** known small LP and integer allocation optima verified independently; infeasible/unbounded/time-limit handled; constraints checked numerically; reproducible Monte Carlo seed and analytic mean/variance fixture. Changing budget affects result through solver rather than hard-coded UI. Export scenario and decision report with provenance.

### P7 — Workflow compiler, reporting, scheduling and optional AI

- [P7.1] Compiler emits standalone Python entry script using pinned Axiom SDK/engine (not dependency-free), Jupyter notebook with actual ordered calls, SQL for supported relational subgraph, portable JSON workflow and artifact manifest, dependency lock and run command. Do not include credentials or raw data unless explicitly opted in. Stable deterministic node order, sanitized names/values, no code injection. Notebook is export only, not arbitrary execution inside app. Export unsupported capability map and errors. CLI `axiom run`, `axiom validate`, `axiom export` with documented commands.
- [P7.2] Reports from real artifacts; HTML/CSV/JSON, later XLSX/PDF as supported; charts, results, citations to internal evidence, assumptions, data version, methods. Scheduled jobs with explicit timezone, DST handling, persisted next trigger, no overlapping runs, idempotent occurrence key and missed-run policy (default skip and record). Clearly state local scheduler runs only while application/runner is active; background service optional later.
- [P7.3] Optional AI copilot, provider adapters and typed tools: inspect schema, propose plan, validate workflow, request run, summarize actual result. Rules: tool calls validated and scoped, approval before mutation/export/external data transmission, no unrestricted code execution, no hidden data upload. Minimized metadata by default, explicit opt-in for rows/text, token/cost budgets, provenance in answers, prompt injection resistance. Core still works without API keys; tests use deterministic stub provider only for provider contract, not fabricated production analysis.
- [P7.4] Package reproducible release, optional desktop launcher, documented installation/backup/restore, accessibility/performance review and demonstration walkthroughs. Desktop build if supported after core gate passes.

**Gate:** reimport a portable workflow into clean workspace with approved fixtures, run exported Python and notebook in documented locked environment, compare numeric/relational outputs within tolerance; supported SQL matches engine and unsupported nodes flagged. Schedule restart/idempotency tested. AI cannot fabricate metrics, bypass permissions or expose secret data; provider disabled/no-key path works. Reports trace each claim to artifact and method.

### P8 — Enterprise extension (separate approval required)

- PostgreSQL metadata migration, object storage adapter, isolated worker pools, auth (OIDC), project RBAC, tenancy threat model, audit events, encryption and backups; test cross-tenant isolation and worker sandboxing before public deployment.
- Read-only SQLAlchemy/dlt database connectors (Postgres, SQL Server etc.), API connectors with SSRF protection, secret manager, incremental watermark/CDC where supported, schema drift, idempotent loads and connector health. dbt/Dagster adapters and model-serving REST endpoints only when use cases warrant them.
- Multi-user scale benchmarks, observability, signed artifacts/plugins, plugin SDK and deployment review. Do not claim enterprise readiness without threat model, security testing, backup restore and load evidence.

## 7. Signature differentiation: the Analytical Workflow Compiler

The core IP is not an LLM wrapper: it is Axiom's typed analysis IR, validated node contracts, execution planner, provenance system and evidence model. Users build the same operation through guided UI, DAG, SQL (subset) or approved AI plan; underlying computation comes from one registered implementation. A saved analysis becomes a rerunnable, versioned computational object. P2 delivers the first replayable graph; P7 delivers portable code/notebooks and richer export.

For each supported compiler target, record input requirements, dependency/runtime versions, whether source snapshots are included, supported methods, expected outputs and limitations. Code exports must execute, not merely look plausible. A SQL target cannot represent causal estimation, arbitrary Python methods or all ML algorithms; return partial/subgraph export only with explicit user selection. The CLI should not depend on a running web UI.

## 8. Synthetic demonstration portfolio

Build deterministic generator(s) with seed 42 (allow override), small independently checkable golden fixtures plus larger benchmark variants. Do not use employer data or sensitive records.

| Demo | Tables/documents | End-to-end story |
|---|---|---|
| Commercial | customers, orders, payments, branches | ingest, join, reconcile, diagnose revenue change, segment, forecast, allocate recovery budget |
| Technical | equipment, maintenance events, faults, downtime | quality, trend, failure model, maintenance effect under explicit assumptions, resource allocation |
| Research | survey respondents, treatment/outcome, transcripts | clean, inferential test, causal effect on synthetic ground truth, code transcripts, mixed methods |

Start P1 with small commercial dataset (e.g. 8 rows with known duplicates/nulls and exact values), generate technical/research only when corresponding gates require them. Include dictionary of fields, units, data-generating process, known ground truth, expected result calculations and synthetic-data notice.

## 9. Quality, security and release checklist

- Unit: schemas, graph order/cycles, transforms, metric math, solver feasibility, method assumptions, cache invalidation, safe paths.
- Integration: migrations, storage atomicity, API auth/origin, import failures, runner claims/recovery, no partial successful artifacts, cancellation, replay, exports and restore.
- Security: path traversal, symlink, oversized/decompression input, formula injection in CSV exports (escape user strings for spreadsheet-safe exports; preserve raw typed data separately), SQL exfiltration/writes, project access scope, secret leakage, prompt injection, arbitrary code/model deserialization. Test resource limits and safe error messages. No real credentials in fixtures.
- UI: real browser journey, keyboard access, contrast, page refresh, error states, no fabricated charts, run status and result provenance. Generated OpenAPI schema drift check.
- Performance: benchmark deterministic data sizes, report machine/runtime versions, rows/columns, elapsed time, peak memory, exact vs sampled; prevent unbounded API payloads. Establish budgets after measurement; CI smoke thresholds conservative.
- Reproducibility: lockfiles, versioned node schemas, seeds, deterministic fixture tests, manifests and portable export replay. Use tolerance for floating-point comparisons. Record environment/platform limitations.
- Backup: coherent metadata snapshot (SQLite backup API or quiesced copy; never blindly copy active WAL DB) plus referenced blobs; checksum and restore test. Document local data deletion/retention and license/third-party notices.
- Release: README with screenshots only of real product, install/run/test commands, implemented features and limitations, demo steps, architecture diagram, changelog and safe license review. No public deployment/push until approved.

## 10. Implementation references (verify current APIs before use)

- Claude Code project instructions: https://code.claude.com/docs/en/memory
- DuckDB Python and concurrency: https://duckdb.org/docs/stable/clients/python/overview and https://duckdb.org/docs/current/connect/concurrency
- DuckDB security: https://duckdb.org/docs/current/operations_manual/securing_duckdb/overview
- FastAPI: https://fastapi.tiangolo.com/ ; Pydantic: https://docs.pydantic.dev/ ; uv: https://docs.astral.sh/uv/
- Polars: https://docs.pola.rs/ ; Arrow: https://arrow.apache.org/docs/ ; React Flow: https://reactflow.dev/
- SciPy: https://docs.scipy.org/doc/scipy/ ; Statsmodels: https://www.statsmodels.org/stable/
- scikit-learn leakage guidance: https://scikit-learn.org/stable/common_pitfalls.html
- DoWhy: https://www.pywhy.org/dowhy/ ; OR-Tools: https://developers.google.com/optimization
- Jupyter nbformat: https://nbformat.readthedocs.io/ ; SQLGlot: https://sqlglot.com/

The libraries are candidates until compatibility/license checks pass. No claim is made that the architecture has been implemented, load-tested, or security-certified. Phases, limits and stack are deliberate defaults; record necessary deviations and their trade-offs rather than quietly weakening requirements.
