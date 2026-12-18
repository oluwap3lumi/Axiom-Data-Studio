# Reports and scheduling (P7.2)

## Reports

A report is a definition that names stored results: statistical results, model versions, decision runs and workflow node outputs. It can also contain author text. Rendering **quotes** values from the stored, checksummed artifacts. Nothing is recomputed, estimated or generated, and no LLM is involved.

| Section kind | Source | What is quoted |
|---|---|---|
| `text` | the author | the text itself, labelled "author text" in HTML; it is never treated as evidence |
| `analysis_result` | a stored statistical result (P3) | headline statistics from the result envelope; selected result tables |
| `model_version` | a stored model (P4) | held-out test (or backtest) metrics of each candidate, with the selected model and baseline marked; model-card limitations |
| `decision_run` | a stored decision run (P6) | solver status; objective and decision values only when the run passed the independent feasibility check; Monte Carlo summaries with draws and seed |
| `workflow_output` | a node output of a workflow run (P2) | the first rows of the output table (up to a stated limit) |

Every rendered value is a **claim**: `{label, value, unit, evidence: "E#", pointer}`. Each evidence entry `E#` records:

- the artifact id and sha256;
- the method (id and version);
- the source object and run id;
- the dataset versions it was computed from.

The `pointer` is a JSON pointer into the stored envelope, or `table:<row>/<column>` for a cell in a Parquet table. Charts are bar charts drawn from claims, so every bar is a claim as well.

A render is immutable and stores JSON, HTML and CSV artifacts plus a content hash. Editing a report's definition creates new renders; existing renders stay valid. **Verify** (`GET /report-renders/{id}/verify`):

1. re-opens each cited artifact;
2. checks its sha256;
3. resolves every pointer;
4. compares the stored value with the claim.

Any edited number, missing artifact or changed file is reported as a failure. Verify reports a failure; it never repairs the report.

The HTML export is self-contained: inline SVG, no scripts and no external requests. Author text is escaped.

## Scheduling

A schedule runs a saved **workflow revision** (a run on that pinned revision) or renders a **report**. Triggers are hourly (at a minute), daily, weekly (chosen weekdays) or monthly (day 1–28), at a local time in a named IANA time zone. The zone data comes from the `tzdata` package so behaviour does not depend on the operating system.

**Schedules run only while the Axiom runner is running.** The scheduler is a thread inside the runner process. It is started by `pnpm dev`, can be disabled with `AXIOM_SCHEDULER=off`, and checks for due schedules every 15 s. There is no system service, and no wake-up from sleep.

### Time zones and DST

- Occurrences are computed in local wall time and converted to UTC. A daily 09:00 Europe/London schedule runs at 09:00Z in winter and at 08:00Z in summer.
- **Nonexistent local times** (inside a spring-forward gap) run once, shifted forward by the gap. For example, 01:30 on 29 March 2026 in London runs at 02:30 BST. The preview marks these.
- **Repeated local times** (the fall-back hour) run once, at the first occurrence.
- For hourly schedules, a shifted gap time that lands on the same instant as a real time is merged into one occurrence.

### Idempotency, overlap and missed runs

- The **occurrence key** is the local wall time (`YYYY-MM-DDTHH:MM`). A unique `(schedule, key)` row is inserted before any job is queued, inside a short `BEGIN IMMEDIATE` transaction. Because of this, a restart, a rewound checkpoint, or two schedulers ticking at once cannot start the same occurrence twice.
- `checked_until` and `next_run_at` are persisted, so a restart resumes where it stopped.
- **No overlap:** if the schedule's previous job is still queued or running, the occurrence is recorded as `skipped_overlap`.
- **Missed runs:** an occurrence more than 5 minutes in the past, typically because the runner was stopped, is missed. Under policy `skip` (the default), each missed occurrence is recorded as `skipped_missed`. Under `run_latest`, only the most recent missed occurrence runs, and only if nothing is on time. It is marked as a late run.
- A target that cannot start (for example, a deleted report) is recorded as `failed_to_start` with the reason.

Every occurrence and its outcome appears in the schedule's history on the **Schedules** page and in `GET /projects/{id}/schedules`.

## Tests

- `tests/unit/test_scheduling.py`:
  - London daily across both DST changes;
  - gap and repeated times;
  - hourly through DST, with unique keys;
  - weekly and monthly rules;
  - invalid triggers and time zones.
- `tests/integration/test_scheduler.py` covers lifecycle, overlap, a missed run after a three-day stop, and restart with a new application state on the same workspace. It also covers:
  - concurrent tickers starting each occurrence exactly once;
  - `run_latest` with a report target;
  - refusals;
  - preview and pause.
- `tests/integration/test_api_reports.py` traces every claim, table cell and chart bar to an artifact and its method. Any altered claim fails verification, and renders are immutable. It also covers refusals.
- Browser test `apps/web/e2e/p7-reports-schedules.spec.ts`: a report from a decision run is rendered and verified; a schedule is previewed, created, paused and resumed.

## Limitations

- No email or other delivery. Renders are stored and downloaded from the Reports page.
- No PDF export. Print the HTML export if a PDF is needed.
- No cron expressions. Monthly days are limited to 1–28, so that every month has the day.
- The schedule targets are pinned. A workflow schedule runs the selected revision, not "latest", so results do not change silently when a workflow is edited.
