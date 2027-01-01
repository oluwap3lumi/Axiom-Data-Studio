# ADR-027: Production observability

- Status: accepted (2027-01-01)
- Extends: ADR-017 (logs, metrics, signed outputs), ADR-015 (worker pools), ADR-019 (rate limits), ADR-022/023 (PostgreSQL, backups), ADR-024 (object storage)
- Guide: [docs/operations/observability.md](../operations/observability.md)

## Context

ADR-017 gave the API JSON logs with a request id, a token-protected `/metrics` endpoint
(HTTP counts and latency, audit and rate-limit counters, queue depth) and `/ready`. That was
not enough to run the service:

- Runners and the `axiom-admin` commands (backups, audit verification) export nothing. A
  dead runner, a failed nightly backup or a broken audit chain was invisible until someone
  looked.
- No metric covered database latency, pool saturation, object-storage failures,
  authentication failures, sessions, job failures or retries, or process resources.
  Restarts could not be detected.
- `/ready` ran its checks one after another with no timeout, so a hanging dependency hung
  the probe. It did not say which dependency failed or how slowly.
- A log line from a job could not be tied to the request that queued it.
- No alert rules, dashboards or response procedures existed.

Constraints: no new runtime dependency, no metrics port on runners (they are sandboxed
hosts with an egress allowlist), several API hosts behind one proxy, and `/metrics` must
stay private.

## Decision

1. **Correlation.** Each request gets a `trace_id`. It is the proxy's `X-Request-ID`
   (nginx `$request_id`, forwarded by the BFF) or the W3C `traceparent` trace id if
   either is a valid 32-hex id, otherwise a new one. Invalid or all-zero ids are ignored.
   The id is returned as `X-Trace-ID`, stored on jobs queued by the request
   (`jobs.trace_id`, migration 0018), and set in the runner and the job process. Every log
   line carries `request_id`, `trace_id`, and `project_id`, `job_id` and `run_id` when
   known. nginx writes JSON access logs with the same id.
2. **Redaction.** On top of the ADR-025 masking of configured secrets, the formatters
   drop extra fields whose names look sensitive (password, passphrase, token, secret,
   API or private key, authorization, cookie, credential, signature, DSN, connection
   string). They also rewrite signed-URL query
   parameters (AWS and Google signatures, `sig`, `access_token`, `id_token`, `code`),
   bearer and basic credentials, and passwords in URLs. Slow-statement logs carry the
   statement type and duration only, never SQL text or parameters.
3. **Runners and maintenance report through the database.** A runner registers in
   `runner_instances` at start, renews every `max(5, 2 × heartbeat)` seconds with its
   slots, busy slots and counters, and marks itself stopped at exit. `axiom-admin backup`,
   `verify` and `audit-verify` write their outcome to `ops_runs`. Every API host exports
   these rows, so rules aggregate with `max by(...)` and each fact appears once. Recording
   is best effort and never changes a command's result. The worker role can write only
   `runner_instances` (not `ops_runs`). Values it writes are validated before export: finite,
   non-negative numbers and short lower-case keys only.
4. **Metrics.** The in-house text exposition gains gauges and standard process metrics
   (`process_cpu_seconds_total`, `process_resident_memory_bytes`, `process_open_fds`,
   `process_max_fds`, `process_start_time_seconds`). New series cover: DB statement
   latency by type, DB errors by kind (unavailable, pool timeout, other), pool usage,
   object-store requests, latency and failures by operation, auth failures by kind and a
   fixed reason list, active sessions and users, job failures, retries and durations over
   15 minutes, runners up and lost, slots, restarts, backups and audit verification, and
   per-dependency health and check latency. `/metrics` still returns 200 when the database
   is down. It then reports `axiom_metrics_database_ok 0` and omits the database-backed
   series rather than reporting zeros.
5. **Health.** `/live` answers without touching dependencies. `/ready` runs the database,
   schema, object-store and signing-key checks in parallel, each with a timeout
   (`AXIOM_READY_TIMEOUT_S`, default 5 s) and at most 4 in flight per dependency, so
   repeated probes cannot pile up threads. It returns the checks plus per-dependency
   latency. The runner check (pools with queued jobs but no live runner) is reported but
   does not make the API unready.
6. **Alerting.** `deploy/monitoring/` holds a Prometheus scrape example (bearer token from
   a file), 56 rules in 9 groups, promtool unit tests, an Alertmanager example with
   grouping and inhibition, and a generated Grafana dashboard. The API SLO is 99.5% of
   requests without a 5xx, alerted by multi-window burn rates (14.4× over 1 h and 5 min,
   6× over 6 h and 30 min). Every alert has severity, owner, component, alert group and a
   runbook anchor that a test checks against the guide.

## Consequences

- Operators can see runner loss, queue delay, failed jobs, backups and audit
  verification without access to runner hosts. A failure that cannot reach the database
  goes unrecorded; the staleness alerts (`AxiomBackupTooOld`, `AxiomAuditVerifyStale`,
  `AxiomRunnerLost`) cover that case.
- The window gauges (`*_last_15m`) are computed from job rows, not counters. They are
  exact for the window but cannot be summed with `increase()`.
- Runner figures are reported by the runner itself. They are validated, but a compromised
  worker role could still report false busy or memory values. They are an operational
  signal, not evidence.
- Memory and file-descriptor process metrics exist only on Linux.
- The thresholds are starting assumptions, not measurements of a real workload. Tune them
  after a few weeks of data.
- Migration 0018 adds two tables, one nullable column and two indexes. No data is
  rewritten. Rolling back the code needs no downgrade; the downgrade drops only the new
  objects.

## Alternatives considered

- **`prometheus_client`.** Its multiprocess mode needs a shared directory and does not
  cover runners on other hosts. The existing exposition is small and tested. Rejected for
  now.
- **Runner metrics endpoints or a Pushgateway.** Either adds a listening port or an
  egress target on sandboxed hosts and new infrastructure. The database is already
  shared and access-controlled. Rejected.
- **OpenTelemetry tracing.** It would need an SDK, a collector and trace storage. A
  shared trace id in logs and jobs is enough to investigate incidents today. Deferred
  until there is a concrete need.
- **Static thresholds on error counts.** They page on small blips at low traffic and miss
  slow burns. Rejected in favour of error-budget burn rates.

## References

- Prometheus exposition format and naming: https://prometheus.io/docs/instrumenting/exposition_formats/ and https://prometheus.io/docs/practices/naming/
- Prometheus unit tests for rules: https://prometheus.io/docs/prometheus/latest/configuration/unit_testing_rules/
- Alertmanager grouping and inhibition: https://prometheus.io/docs/alerting/latest/configuration/
- Multi-window burn-rate alerts: Google SRE Workbook, "Alerting on SLOs"
- W3C Trace Context: https://www.w3.org/TR/trace-context/
