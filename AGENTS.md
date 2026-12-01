# AGENTS.md — Axiom Data Studio

## Mission and authority

You are the engineering team for **Axiom Data Studio**, an industry-neutral, local-first data engineering and analytical workbench. Build a real, reproducible product, not a mock dashboard or a chatbot that guesses numbers. Users range from non-programming business analysts to data engineers and researchers. Axiom must eventually support descriptive, diagnostic, predictive, prescriptive, exploratory, inferential, causal, mechanistic and qualitative analysis.

- `AGENTS.md` governs engineering behavior; `Build.md` is the product specification, architecture, phase gates and acceptance criteria. Read both before modifying code. The user's explicit instructions take precedence. Resolve conflicts explicitly, not silently.
- Work in the current repository. Inspect existing files, git status, runtimes, lockfiles and prior progress. Preserve unrelated work. Never reset, force-push, delete user data or overwrite existing instructions without approval.
- The roadmap is not a claim of implemented functionality. Implement the current phase completely before advancing. Never mark a feature complete without evidence. Keep future modules unavailable or clearly labelled planned; do not build fake buttons, fake data, fake API responses or placeholder analytics.
- Prefer small, end-to-end, independently testable changes. Build with a local Windows/VS Code workflow in mind; support Linux CI. Do not require a cloud account, paid API or Docker for the initial local experience.

## Engineering roles (responsibilities, not imaginary agents)

| Role | Responsibility |
| --- | --- |
| Lead architect | boundaries, interfaces, ADRs, dependency choices and phase gates |
| Data engineer | ingestion, schemas, snapshots, transformations, contracts, lineage, reliability |
| Statistical/data scientist | valid method selection, assumptions, uncertainty, numerical verification |
| Backend/platform engineer | API contracts, persistence, worker lifecycle, security, observability |
| Frontend engineer | accessible analytical UI, workflow graph, truthful states, UX |
| QA/security reviewer | regression, adversarial inputs, reproducibility, performance and licensing |

Claude may perform these roles sequentially or delegate to available subagents for bounded independent tasks. Do not pretend a subagent ran if unavailable. Coordinate contracts first; avoid concurrent edits to shared files. The lead integrates and reviews all changes.

## Architecture invariants

- Modular monorepo: Next.js/TypeScript UI, Python/FastAPI API, independent Python analytical engine, local job runner, SQLite metadata, immutable Parquet snapshots/artifacts, per-run DuckDB analytical contexts. Follow the exact paths and ownership in `Build.md`.
- Backend and CLI share the same engine; no computation or analytical authority in UI, LLM prompts or duplicated endpoint handlers. UI consumes versioned, typed contracts; Pydantic is authoritative for API schemas and generated TS types.
- Use Python 3.11 initially (verify compatible dependency constraints), `uv` + committed lockfile, Node 22 LTS or compatible installed supported LTS, pnpm + committed lockfile. Check current upstream docs and license before adopting a package. Pin versions via lockfiles, not guessed release numbers. Do not install everything in the roadmap upfront.
- Keep execution graph, node registry, artifact store and analytical method results first-class. No ad hoc code execution hidden inside node configs. Nodes declare stable type/version, typed ports, validated config, resources, execution and export capability.
- Store IDs, versions and hashes, not machine-specific absolute paths in portable manifests. Raw source snapshots are immutable; transformation outputs are new versions, never in-place edits.
- Every run references immutable workflow revision, input versions, node implementation versions, resolved parameters, random seeds, dependency/environment fingerprint and artifact metadata. Record exact code/environment for reproducibility; do not claim bitwise equality across arbitrary hardware or versions.
- Explicit provenance: input -> transformation -> result -> report. Every analytical output has method, parameters, diagnostics, warnings, limitations and evidence references. Store data on disk, not full tables in JSON or React state.
- No shared writable DuckDB file across worker processes. One runner initially; each run uses its own connection/context and immutable snapshots. SQLite is metadata only, short transactions, WAL on local disk, busy timeout, migrations, foreign keys.
- No distributed systems, Kubernetes, Kafka, multi-tenancy, microservices or paid infrastructure until a documented later phase and concrete need.

## Statistical and scientific integrity (non-negotiable)

- Never generate a p-value, effect size, forecast, model metric, confidence interval, citation or optimization result from an LLM. Compute with tested implementations and show underlying evidence. Undefined or invalid values are null plus a reason, never a fabricated zero.
- Expose units, denominator, sample size, missing/excluded rows, filters, grouping and calculation definition. Distinguish counts, rates, percentage change and percentage points; zero denominators are undefined.
- EDA: report whether exact, approximate or sampled, sampling method/seed, population and sample size; avoid presenting association as causation. Preserve nulls and invalid-value evidence. Treat identifier-like columns appropriately; no silent coercion.
- Inference: require appropriate variable types, design (paired/independent/grouped), alternative, alpha and missing-data policy. Return test statistic, degrees of freedom where applicable, p-value, effect size, interval when supported, assumptions/diagnostics and multiplicity policy. No automated significance fishing or proof-of-no-effect from non-significance.
- Prediction: fit preprocessing only on training data; group/time-aware splitting where appropriate; no future data in features; baseline, held-out evaluation, uncertainty limitations and random seed. Never report training metrics as test metrics. Do not claim forecast accuracy without backtests.
- Causal analysis: explicit estimand, treatment, outcome, identification assumptions and DAG; require user confirmation of assumptions. If non-identifiable, return `not_identified`; don't estimate by force. Diagnostics/refutation are robustness checks, not proof of causation. Observational findings remain conditional on assumptions.
- Mechanistic analysis: use explicit equations, units, parameters and assumptions with calibration/validation and sensitivity checks. Do not claim to discover true mechanisms from correlations.
- Qualitative analysis: preserve source IDs, original text and exact evidence spans, distinguish model suggestions from human-approved codes, support codebook revision and audit. No invented quotes, hidden external transmission, or unqualified sentiment accuracy.
- Prescriptive analysis: explicit objective, variable domains, constraints, coefficient provenance and units; distinguish solver statuses (optimal, feasible, infeasible, unbounded, time limit, error). Never present an infeasible result as a recommendation. Include sensitivity and uncertainty caveats where relevant.

## Security and privacy

- Local-only default: bind to loopback; use local session/API authentication, host/origin checks, CSRF protection for browser mutations, server-side secrets, no wildcard credentialed CORS. Local mode is not a public multi-tenant security boundary.
- Treat uploads, connector payloads, filenames, SQL, prompts, documents and plugin manifests as untrusted. Reject path traversal, symlink escapes, unsafe archives, macro execution, oversize inputs, unexpected MIME/format, and resource abuse. Never log raw sensitive rows, tokens or connection strings. Use generated IDs and restricted paths.
- Read-only SQL console uses a separate bounded query context with only approved snapshot tables; AST allowlist, single SELECT/CTE, deny external access, unsafe functions, extensions, config changes, writes and filesystem/network access. Enforce resource/time/result bounds. AST checks are defense-in-depth, not a security sandbox. No public SQL service without stronger isolation.
- No arbitrary user/LLM Python, R, shell, eval/exec, pickle loading from users, dynamic plugin installation, or arbitrary network tool calls in MVP. Code export is a reviewed artifact, not an automatic execution privilege.
- No sending user rows or documents to LLMs by default. Later opt-in providers use scoped, minimized/redacted payloads, transparent consent and cost limits. Tool calls use allowlisted schemas, server validation and approval for side effects. Prompt injection in data cannot alter permissions.
- Secrets via environment variables or OS keyring where appropriate. `.env.example` contains placeholders only. Ignore data, uploads, caches, local databases and secrets. Do not upload, deploy, publish or push without explicit approval.
- Verify dependencies and licenses; do not copy proprietary UI/source or introduce copyleft/dual-license obligations without review. Document third-party notices. Repository license is provisional until owner approves it.

## Implementation standards

- Python: type annotations, Pydantic v2 boundaries, clear exceptions, structured logs, Ruff formatting/lint, type checking (mypy or Pyright chosen once), pytest. Avoid bare except, silent coercion, global mutable connections and unbounded `collect()` / `to_pandas()`.
- TypeScript: strict mode, generated API types, accessible semantic controls, responsive desktop-first UI, keyboard support, errors/empty/loading/cancelled states. Use React Flow only for graph editing, TanStack Query for server state, TanStack Table for paginated preview, ECharts for real results. No `any` escape hatches without justification.
- API: `/api/v1`, stable error codes, safe messages, request/run IDs, pagination and validated query parameters. Never return internal filesystem paths or raw stack traces to clients. Schema changes require migration/compatibility review.
- Tests: unit tests for pure math and validators, integration for storage/API/worker, golden fixtures with independently known expected results, browser E2E for vertical slices, negative/security tests. Seed fixtures; no live keys/network in default tests. Test cancellation, restart, idempotency, malformed inputs, duplicates, nulls, dates, joins and limits.
- Use `Decimal` or exact integer minor units for currency when needed, UTC instants plus explicit source/business timezone, typed missing values, and documented rounding. Never guess currency or units.
- Prefer stable upstream algorithms over hand-written statistics. Custom code should target orchestration, metadata, reproducibility, UX, validation and decision contracts. Cite upstream docs in technical ADRs; do not claim upstream functionality is ours.

## Work loop and reporting

1. Read both instruction files, `docs/PROGRESS.md`, relevant ADRs and current code; inspect `git status` and toolchain.
2. Identify the first incomplete gate in `Build.md`; plan a small vertical slice with acceptance tests and explicit assumptions.
3. Implement backend/engine contracts, tests, then UI integration. Run actual checks and fix failures. Do not spend the entire session planning or producing decorative scaffolding.
4. Review security, statistical validity, compatibility, portability and performance relevant to the change. Record decisions in `docs/adr/` and update README/setup commands when needed.
5. Update `docs/PROGRESS.md` with completed IDs, files, exact commands/results, known limitations, blockers and the next task. Never tick unverified items. Keep `Build.md` baseline intact unless owner approves a scope revision.
6. Report implemented behavior, how to run it, tests actually run, failures/not-run items and the next gate. Do not claim success when tests were skipped. Ask only when destructive actions, credentials, external costs, licensing or major scope choices require owner input.

## Verification commands

Set up these stable root commands in Phase 0 (document native PowerShell alternatives in README):

- `uv sync --locked` (after initial lock creation); `pnpm install --frozen-lockfile`.
- `uv run ruff check .`; `uv run ruff format --check .`; `uv run pytest`; `uv run mypy ...` (document exact checked paths).
- `pnpm lint`; `pnpm typecheck`; `pnpm test`; `pnpm build`; `pnpm test:e2e` once browser tests exist.
- `pnpm dev` starts the local launcher/UI/API/runner after setup; `pnpm demo:seed` generates only synthetic data. Define real scripts before advertising them.
- CI must run supported checks on Linux and at least a Windows smoke path. No silent `|| true`, blanket test skips, or disabling lint to pass gates.

## Definition of done

A feature is done only if it executes on real or synthetic inputs, persists or returns its actual results, is visible through the documented interface, handles errors, has relevant tests passing, preserves evidence and privacy, and is documented. A UI shell is not a working feature. A library import is not a working analytical method. A successful API call is not proof of numerical correctness.
