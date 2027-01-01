# Observability: logs, health checks, metrics and alerts

Axiom Data Studio in server mode: what it reports, how to collect it, what the shipped alerts mean and what to do when one fires. Design: [ADR-027](../adr/ADR-027-production-observability.md) (builds on [ADR-017](../adr/ADR-017-observability-signing-load.md)).

Everything here uses your own Prometheus, Alertmanager and Grafana. Axiom does not include or run them.

| File | What it is |
|---|---|
| [`deploy/monitoring/prometheus/prometheus.yml`](../../deploy/monitoring/prometheus/prometheus.yml) | Scrape configuration |
| [`deploy/monitoring/prometheus/rules/axiom-rules.yml`](../../deploy/monitoring/prometheus/rules/axiom-rules.yml) | Recording and alerting rules |
| [`deploy/monitoring/prometheus/tests/axiom-rules.test.yml`](../../deploy/monitoring/prometheus/tests/axiom-rules.test.yml) | `promtool` unit tests for the rules |
| [`deploy/monitoring/alertmanager/alertmanager.yml`](../../deploy/monitoring/alertmanager/alertmanager.yml) | Routing, grouping and muting |
| [`deploy/monitoring/grafana/`](../../deploy/monitoring/grafana/) | Dashboard and provisioning files |
| [`deploy/monitoring/systemd/`](../../deploy/monitoring/systemd/) | Timers for the nightly backup, the hourly signed audit checkpoint and the daily audit check |

`bash scripts/check-monitoring.sh` validates all of them with `promtool` and `amtool`. CI runs it too, together with `scripts/ci-monitoring-e2e.sh`, where a real Prometheus scrapes a running API.

## 1. Logs

**Format.** With `AXIOM_LOG_FORMAT=json` (the default in server mode), each API, runner and job process writes one JSON object per line to standard error. systemd's journal collects it. Ship the journal to your log store; Axiom has no log shipper of its own.

**Fields.**

| Field | Meaning |
|---|---|
| `ts` | UTC time, milliseconds |
| `level` | Log level |
| `service` | `api`, `runner` or `job` |
| `logger` | Python logger name |
| `message` | Fixed text |
| `request_id` | Per request. Also in error responses, the `X-Request-ID` header and audit events |
| `trace_id` | The proxy's request id: see below |
| `project_id` | The project a request or job works on. An id, never a name |
| `job_id`, `run_id` | The job being run |
| others | Counts, codes, durations, route templates |

**Following one request.** nginx sends its `$request_id` to the API as `X-Request-ID`, and the API logs it as `trace_id`.
- Trace ids are accepted only in these forms: 32 hex digits, or the trace id inside a W3C `traceparent` header. Anything else is replaced with a new id.
- The id is returned as `X-Trace-ID`.
- It is stored on every job the request queues (`jobs.trace_id`), so the runner's and the job process's lines carry it too.
- So one `trace_id` finds the proxy line, the API lines, the audit event (through `request_id`) and the job's lines.
- The nginx example's `axiom_json` format logs the path without its query string. It also logs the client address, so set a log retention period that suits that.

**Never logged:**
- passwords, tokens, keys, cookies, signed URLs, connection strings;
- row values, SQL text, exception messages.

Exceptions are logged as their type and stack frames only. Every line also passes two masks:
- configured secret values are replaced by `[redacted]`;
- so is secret-shaped text: `X-Amz-Signature=`, `sig=`, `code=` and similar query parameters, `Bearer …` and `Basic …` credentials, and passwords in URLs.

Field values whose key names a secret (`password`, `token`, `cookie`, `api_key`, `secret`, …) are masked as well. User ids are not in ordinary log lines; the audit trail holds them, joined by `request_id`.

**Slow statements.** Statements slower than `AXIOM_DB_SLOW_QUERY_MS` (default 1000) log `slow database statement` with the statement type (`select`, `update`, …) and its duration. The SQL text is never logged.

## 2. Health endpoints

All of these are on the API, under `/api/v1`, and are not in the API schema.

| Endpoint | Use for | Checks | Answers |
|---|---|---|---|
| `GET /live` | liveness (restart when it fails) | nothing but the process | 200 `{status: "alive"}` |
| `GET /ready` | readiness (take out of the load balancer when it fails) | required: the metadata database answers `SELECT 1`, the schema is at this release's head, the object store answers HeadBucket (if configured), the signing key loads. Reported but not required: runners | 200 or 503, with `checks` (true/false) and `dependencies` (ok, required, latency_ms, detail) |
| `GET /health` | backward compatibility | the database and schema revision | 200 or 503 |
| `axiom-runner --check` | runner start-up (`ExecStartPre`) | the ADR-026 host checks | exit 0 or 1 |

**Timeouts.** Each readiness check has `AXIOM_READY_TIMEOUT_S` (default 5 s) to answer; a slower check counts as failed.
- At most 4 checks of one dependency run at once. A database that hangs therefore cannot pile up threads; further probes fail at once.
- Set the probe's own timeout above `AXIOM_READY_TIMEOUT_S`.

**Liveness ignores dependencies on purpose.** A database outage should take every API process out of rotation (readiness). It should not make the supervisor restart every healthy process (liveness).

**Runners in readiness.** The `runners` entry names any pools that have queued jobs but no runner up. It does not make the API unready, because the API still serves reads without runners. The `AxiomNoRunnerForQueuedJobs` alert covers that case.

## 3. Metrics

**Access.** `GET /api/v1/metrics` answers only with `Authorization: Bearer <AXIOM_METRICS_TOKEN>`:
- The token must be at least 32 characters and differ from the service token. The `_FILE` form is supported.
- Without a configured token, or with the wrong one, the answer is 404, the same as a path that does not exist.
- nginx and the web server (BFF) both refuse the path from the public site.
- Scrape every API host on loopback, or through the private TLS listener at the end of `deploy/nginx/axiom.conf`. Keep the token in a file readable only by Prometheus (`credentials_file`).
- Runners expose no port. They report through the database, and the API exports what they report.

**If the database is down,** the scrape still answers with the process, HTTP and dependency series:
- `axiom_dependency_up{dependency="database"} 0`;
- `axiom_metrics_database_ok 0`.

The series read from the database are then missing. Rules that need them simply stop evaluating, while `AxiomDatabaseUnavailable` fires.

**Per process or shared.**
- *Per process:* HTTP, authentication, database-pool, object-store and `process_*` series describe the API process you scrape. Scrape every API host.
- *Shared:* job, runner, session and maintenance series are read from the database, so every host exports the same values. The rules aggregate them with `max by (…)`, so one problem fires once.
- *Labels:* fixed vocabularies only (route templates, statement types, S3 operation names, error codes, pools, runner ids). Never user data, paths with values, or addresses.

### Catalogue

| Series | Type | Labels | What it measures |
|---|---|---|---|
| `axiom_info` | gauge | version, schema_revision, mode, metadata, object_store | Release and configuration |
| `axiom_dependency_up`, `axiom_dependency_check_duration_seconds` | gauge | dependency | This scrape's readiness checks |
| `axiom_metrics_database_ok` | gauge | | 1 if the database-backed series were read |
| `process_cpu_seconds_total`, `process_resident_memory_bytes`, `process_virtual_memory_bytes`, `process_open_fds`, `process_max_fds`, `process_threads`, `process_start_time_seconds` | standard | | This API process. Memory, file descriptors and threads on Linux only, from `/proc`; left out elsewhere rather than reported as 0 |
| `axiom_http_requests_total` | counter | method, route, status | API requests |
| `axiom_http_request_duration_seconds` | histogram | method, route | API latency |
| `axiom_auth_failures_total` | counter | kind (`service_token`, `session`, `permission`, `sign_in`), reason | Refused requests and sign-ins |
| `axiom_rate_limited_total`, `axiom_signin_lockouts_total` | counter | bucket | Rate-limit refusals and sign-in lock-outs (ADR-019) |
| `axiom_audit_write_failures_total` | counter | | Audit events lost after their change committed |
| `axiom_db_pool_connections`, `axiom_db_pool_max_connections` | gauge | state (`in_use`, `idle`) | Connection-pool saturation |
| `axiom_db_query_duration_seconds` | histogram | statement | Database latency as the API sees it |
| `axiom_db_errors_total` | counter | kind (`unavailable`, `pool_timeout`, `other`) | Database errors |
| `axiom_db_slow_queries_total` | counter | statement | Statements over `AXIOM_DB_SLOW_QUERY_MS` |
| `axiom_object_store_requests_total`, `axiom_object_store_request_duration_seconds` | counter, histogram | operation, outcome (`ok`, `missing`, `error`) | S3 calls |
| `axiom_object_store_errors_total` | counter | operation | Failed object-store operations |
| `axiom_jobs` | gauge | state, kind, pool | Queue depth (`state="queued"`) and every other state |
| `axiom_job_queue_oldest_age_seconds` | gauge | pool | Wait of the oldest queued job |
| `axiom_job_start_delay_seconds`, `axiom_job_duration_seconds` | gauge | pool, quantile | Queue delay and run time of jobs in the last 15 minutes |
| `axiom_jobs_finished_last_15m` | gauge | pool, kind, state | Finished jobs |
| `axiom_job_failures_last_15m` | gauge | pool, kind, error_code | Failed jobs |
| `axiom_job_retries_last_15m` | gauge | pool | Retries queued |
| `axiom_jobs_lease_expired` | gauge | pool | Running jobs whose runner stopped renewing |
| `axiom_runners` | gauge | pool, status (`up`, `lost`) | Worker availability |
| `axiom_runner_slots`, `axiom_runner_slots_busy` | gauge | pool | Worker-pool capacity and use |
| `axiom_runner_starts_last_hour` | gauge | pool | Runner restarts |
| `axiom_runner_start_time_seconds`, `axiom_runner_heartbeat_age_seconds` | gauge | pool, runner | Each runner that is up |
| `axiom_runner_cpu_seconds_total`, `axiom_runner_resident_memory_bytes` | counter, gauge | pool, runner | Each runner process (not its jobs) |
| `axiom_runner_jobs_total`, `axiom_runner_object_store_errors_total`, `axiom_runner_db_errors_total` | counter | pool, runner, … | Counters from each runner |
| `axiom_user_sessions_active`, `axiom_users_active` | gauge | window (`15m`, `24h`) | Signed-in sessions and active users (server mode) |
| `axiom_ops_last_run_timestamp_seconds` | gauge | task, outcome | When backup, backup_verify, backup_offsite, audit_checkpoint and audit_verify last finished |
| `axiom_ops_last_run_success` | gauge | task | 1 if the latest run succeeded |
| `axiom_backup_last_size_bytes` | gauge | | Size of the latest successful backup |

**Series from other exporters.**
- *Host CPU, memory and disk:* `node_exporter`.
- *Job resource use:* each job's own cgroup. The per-job figures are recorded in each run's `resource_usage` (ADR-026), not in Prometheus.
- *Database server statistics:* optionally `postgres_exporter`.

**Naming review.** The ADR-017 names are unchanged, so existing queries keep working. New series follow the Prometheus conventions: base units, `_total` for counters, `_seconds` and `_bytes` suffixes, and the standard `process_*` names.

One exception: the 15-minute job series (`*_last_15m` and the `quantile` gauges) are computed from the jobs table at scrape time. They are not counters, because jobs are finished by many runners on many hosts and no single process sees them all. Rules use them as they are, never through `rate()`.

## 4. Service objectives

The alert thresholds assume these objectives. Change them to suit your workload, and keep the `for:` durations so that short blips do not page.

| Objective | Target | Alerts |
|---|---|---|
| API availability | 99.5% of requests answer without a 5xx over 30 days (error budget 0.5%) | `AxiomApiErrorBudgetBurnFast` (14.4× burn over 1 h and 5 min: 2% of the month's budget in an hour), `AxiomApiErrorBudgetBurnSlow` (6× over 6 h and 30 min) |
| Interactive latency | p95 under 1.5 s. Uploads, downloads, exports, SQL runs, copilot messages and render requests are excluded | `AxiomApiHighLatency`, `AxiomApiVeryHighLatency` |
| Job start | p95 queue delay under 5 minutes | `AxiomJobStartDelayHigh`, `AxiomJobQueueDelayHigh`, `AxiomJobQueueStalled` |
| Backups | a successful backup at least every 24 h (alerting at 26 h), copied off-site | `AxiomBackupFailed`, `AxiomBackupTooOld`, `AxiomBackupNeverSucceeded`, `AxiomBackupOffsiteFailed`, `AxiomBackupOffsiteTooOld` |
| Audit integrity | a signed checkpoint copied to the locked bucket at least every 3 h; the chain, checkpoints and external copy verified daily | `AxiomAuditChainBroken`, `AxiomAuditVerifyStale`, `AxiomAuditVerifyNeverRun`, `AxiomAuditCheckpointFailed`, `AxiomAuditCheckpointTooOld`, `AxiomAuditCheckpointNeverRun` |

The error-budget alerts need at least 100 requests in the hour (300 in 6 hours). Below that a handful of errors is not a meaningful rate; the individual errors are in the logs.

## 5. Alerts

**Severity.**
- `critical` pages the on-call now.
- `warning` goes to chat or a ticket for the next working hours.
- `info` is recorded but not sent.

**Ownership.** Owners are roles; map them to your teams in `alertmanager.yml`:
- `platform`: runs the hosts, database, storage and runners;
- `security`: authentication abuse and audit integrity;
- `data-operations`: backups and restores.

**Noise control.**
- `for:` durations ride out blips.
- Alertmanager groups by `alertname` and `pool`, so five API hosts reporting one database outage send one message.
- The critical alert of an `alertgroup` mutes its warning.
- A database outage mutes the API, job and runner alerts it causes.
- A missing API target mutes everything else.
- Repeats: every hour for critical alerts, every 12 hours for warnings.

| Alert | Severity | Owner | Fires when |
|---|---|---|---|
| AxiomApiDown | critical | platform | An API target cannot be scraped for 3 min (down, or the token is wrong) |
| AxiomApiTargetMissing | critical | platform | Prometheus has no `axiom-api` target at all |
| AxiomApiErrorBudgetBurnFast | critical | platform | Over 7.2% of requests are 5xx, over both 1 h and 5 min |
| AxiomApiErrorBudgetBurnSlow | warning | platform | Over 3% of requests are 5xx, over both 6 h and 30 min |
| AxiomApiHighLatency | warning | platform | Interactive p95 over 1.5 s for 15 min |
| AxiomApiVeryHighLatency | critical | platform | Interactive p95 over 5 s for 10 min |
| AxiomApiRestarted | info | platform | An API process restarted |
| AxiomApiRestartLoop | warning | platform | 3 or more restarts of one process in an hour |
| AxiomDatabaseUnavailable | critical | platform | An API host cannot reach the database for 2 min |
| AxiomDatabaseSchemaMismatch | critical | platform | The database answers but its schema is not at this release's head, for 5 min |
| AxiomDatabaseSlow | warning | platform | Statement p95 over 250 ms for 15 min |
| AxiomDatabasePoolSaturated | warning | platform | A pool is 90% used for 10 min |
| AxiomDatabasePoolTimeouts | warning | platform | A request timed out waiting for a connection |
| AxiomNoRunnerForQueuedJobs | critical | platform | Jobs are queued in a pool with no runner up, for 5 min |
| AxiomWorkerPoolExhausted | warning | platform | Every slot is busy and jobs have waited over 5 min, for 15 min |
| AxiomRunnerLost | warning | platform | A runner stopped renewing without a clean stop |
| AxiomRunnerRestartLoop | warning | platform | More than 2 starts per running runner in an hour |
| AxiomJobLeaseExpired | warning | platform | Running jobs have had an expired lease for 10 min |
| AxiomRunnerHighMemory | warning | platform | A runner process uses over 1 GiB for 15 min |
| AxiomJobQueueDelayHigh | warning | platform | The oldest queued job has waited over 15 min |
| AxiomJobQueueStalled | critical | platform | The oldest queued job has waited over an hour |
| AxiomJobStartDelayHigh | warning | platform | Start-delay p95 over 5 min for 15 min |
| AxiomJobFailuresRepeated | warning | platform | At least 5 failures and over 50% of one kind's jobs fail, over 15 min |
| AxiomJobFailuresAll | critical | platform | At least 10 failures and 90% or more of one kind's jobs fail |
| AxiomObjectStoreUnavailable | critical | platform | The bucket check fails for 3 min |
| AxiomObjectStoreErrors | warning | platform | 5 or more object-store failures in 10 min (API or runner) |
| AxiomDiskSpaceLow | warning | platform | Under 10% free on a filesystem (node_exporter) |
| AxiomDiskSpaceCritical | critical | platform | Under 5% free on a filesystem (node_exporter) |
| AxiomBackupFailed | warning | data-operations | The latest backup failed |
| AxiomBackupTooOld | critical | data-operations | No successful backup in 26 h |
| AxiomBackupNeverSucceeded | warning | data-operations | No successful backup has ever been recorded (after 1 h) |
| AxiomBackupOffsiteFailed | warning | data-operations | The latest off-site copy failed (ADR-028) |
| AxiomBackupOffsiteTooOld | warning | data-operations | Off-site copies were made before, but none succeeded in 26 h |
| AxiomBackupVerifyFailed | critical | data-operations | The latest backup verification failed |
| AxiomAuditChainBroken | critical | security | The latest audit verification (chain, checkpoints, external copy) failed |
| AxiomAuditVerifyStale | warning | security | No successful audit verification in 26 h |
| AxiomAuditVerifyNeverRun | warning | security | No audit verification has ever been recorded (server mode) |
| AxiomAuditCheckpointFailed | critical | security | The latest signed audit checkpoint or its external copy failed |
| AxiomAuditCheckpointTooOld | warning | security | No successful audit checkpoint in 3 h |
| AxiomAuditCheckpointNeverRun | warning | security | No audit checkpoint has ever been recorded (server mode) |
| AxiomAuditWriteFailures | critical | security | Audit events could not be written |
| AxiomApiHighMemory | warning | platform | An API process over 2 GiB resident for 15 min |
| AxiomApiHighCpu | warning | platform | An API process over 0.9 CPU cores for 15 min |
| AxiomApiFileDescriptors | warning | platform | An API process over 80% of its file-descriptor limit for 10 min |
| AxiomHostHighCpu | warning | platform | A host over 90% CPU for 15 min (node_exporter) |
| AxiomHostLowMemory | warning | platform | Under 10% memory available for 10 min (node_exporter) |
| AxiomSignInFailuresHigh | warning | security | Over 30 failed sign-ins in 10 min (cancellations excluded) |
| AxiomSignInLockouts | warning | security | A client address was locked out |
| AxiomServiceTokenRejected | warning | security | More than 5 requests without the service token in 10 min on one host |
| AxiomPermissionDenialsHigh | warning | security | Over 100 permission denials in 10 min |
| AxiomRateLimitedHigh | warning | security | Over 200 rate-limited requests in 10 min |

### Response procedures

Every alert has a `runbook` annotation that points at one of the sections below. Search the logs by the ids in the alert's labels: `instance`, `pool`, `runner`, `kind`. For a single request, search by `request_id` or `trace_id`.

#### AxiomApiDown

1. Check the API service (named `axiom-api` below, as in the unit example in [server-review.md](../deployment/server-review.md)): `systemctl status axiom-api` and `journalctl -u axiom-api`.
2. `curl -s http://127.0.0.1:8000/api/v1/live` on the host.
3. If the process is up, test the scrape itself: `curl -H "Authorization: Bearer $(cat token-file)" http://127.0.0.1:8000/api/v1/metrics`. A 404 means the token in Prometheus does not match `AXIOM_METRICS_TOKEN`.
4. If it is not up, restart it, then find the cause in the journal: a failed start-up check, the database or the configuration.

#### AxiomApiErrorBudgetBurn

1. Find which routes fail: `sum by (route, status) (rate(axiom_http_requests_total{status=~"5.."}[5m]))`.
2. Read the API's `level=error` lines; each error response's `request_id` is in them.
3. Look for a cause among the other alerts: a `503 database_unavailable` means the database, and object-store errors mean storage.
4. If the errors began at a deployment, roll back ([server review](../deployment/server-review.md)).

#### AxiomApiHighLatency

1. Check database statement time (`axiom:db_query_duration:p95_5m`) and pool use first.
2. Then the API's CPU: one process uses about one core at most. Add API processes or hosts behind the proxy.
3. Slow requests are in the `request` log lines (`duration_ms`).

#### AxiomApiRestartLoop

1. `journalctl -u axiom-api`: look for an out-of-memory kill, a failed start-up check or a crash.
2. Compare with `process_resident_memory_bytes` before each restart.
3. A single `AxiomApiRestarted` after a deployment is expected.

#### AxiomDatabaseUnavailable

1. Is the server up? From the API host, `axiom-admin database-check` reports the connection and the role.
2. Check the credentials (rotated passwords, ADR-025), TLS (`AXIOM_DATABASE_CA_FILE`) and the network.
3. The API answers `503 database_unavailable` while this lasts. Readiness takes the hosts out of the load balancer, and liveness keeps them running.

#### AxiomDatabaseSchemaMismatch

A release is running against a schema it was not built for.
1. Finish the deployment: `axiom-migrate` as the owner role ([postgresql.md](../deployment/postgresql.md)).
2. If it was a rollback, roll back to the release that matches the schema.

#### AxiomDatabaseSlow

1. Check the database server itself: locks, CPU, I/O, autovacuum.
2. The `slow database statement` lines give the statement type and the time.
3. `pg_stat_statements` on the server (if enabled) gives the statement itself.

#### AxiomDatabasePoolSaturated

1. Many concurrent slow requests hold connections: fix slowness first (see above).
2. If the load is genuine, raise `AXIOM_DATABASE_POOL_SIZE` and `AXIOM_DATABASE_MAX_OVERFLOW` within the server's `max_connections` across all hosts, or add API hosts.

#### AxiomNoRunnerForQueuedJobs

1. `systemctl status axiom-runner@<pool>` and its journal.
2. `axiom-runner --check` as the pool user shows failed host checks (ADR-026).
3. A runner that cannot reach the database cannot register: check the database as well.

#### AxiomWorkerPoolExhausted

1. Look at what runs: `axiom_jobs{state="running"}` by kind, and the long jobs in the job list.
2. Add runners (another `axiom-runner@<pool>` host), or raise `AXIOM_MAX_CONCURRENT_JOBS` within the host's memory and the unit's `MemoryMax`.
3. One project cannot take every slot (`AXIOM_MAX_JOBS_PER_PROJECT`).

#### AxiomRunnerLost

1. The runner was killed, crashed or lost the database. Check its journal and the host.
2. Its running jobs are marked interrupted by the next runner's recovery, and their staging space is cleaned up. `AxiomJobLeaseExpired` means recovery has not happened yet, because no runner of that pool is up.
3. Users can retry interrupted jobs.

#### AxiomRunnerRestartLoop

1. `journalctl -u axiom-runner@<pool>`. A failing `ExecStartPre=axiom-runner --check` restarts the unit repeatedly.
2. Fix the host check it names, or the database connection.

#### AxiomJobQueueDelay

1. Are runners up (`axiom_runners`) and busy (`axiom_runner_slots_busy`)?
2. If they are idle, check the pool names: jobs go to their project's pool (`axiom-admin pools`).
3. If they are busy, see AxiomWorkerPoolExhausted.

#### AxiomJobFailuresRepeated

1. The alert names the job `kind`. `axiom_job_failures_last_15m` gives the `error_code`.
2. Act on the error code:
   - `connector_*`: the external source;
   - `object_store_unavailable`: storage;
   - `out_of_memory` or `disk_limit_exceeded`: job limits (ADR-026);
   - `sandbox_unavailable`: runner host checks.
3. The job's log lines carry `job_id` and `trace_id`.

#### AxiomObjectStoreUnavailable

1. From the host, `axiom-admin storage-check`.
2. Check credentials (rotation, ADR-025), the endpoint, TLS and the provider's status.
3. Uploads, downloads and jobs that read or write artifacts fail while this lasts. Metadata-only requests keep working.

#### AxiomDiskSpaceLow

1. Find what grows: `AXIOM_HOME` (uploads, the local cache), the staging directories, `/var/backups/axiom`, or logs.
2. Staging left by killed jobs is removed at runner start.
3. Remove old backups only after a newer backup has been verified.

#### AxiomBackupFailed

1. `journalctl -u axiom-backup`. The error code is also in `ops_runs.details`.
2. Common causes are a full disk, a missing `AXIOM_BACKUP_RECIPIENT` with `AXIOM_BACKUP_ENCRYPTION=required`, and the database or object store being unavailable.
3. Run `systemctl start axiom-backup` once fixed, and check that the alert resolves.
4. If the database itself was down, the failure could not be recorded. `AxiomBackupTooOld` still fires.

#### AxiomBackupOffsiteFailed

The local archive exists, but the copy that survives a site loss does not. Guide: [backup-and-recovery.md](backup-and-recovery.md).
1. `journalctl -u axiom-backup`: the `offsite` part of the output and the error code (`offsite_unavailable`, `offsite_unsafe`, `offsite_unlocked`, `offsite_exists`, ...).
2. `axiom-admin backup-offsite-check` shows versioning and Object Lock on the off-site bucket.
3. Once fixed, copy the missed archive: `axiom-admin backup-push /var/backups/axiom/<archive>`. Existing copies are never replaced.
4. `offsite_unlocked` means the bucket accepted the upload without the requested lock: treat that copy as deletable and fix the bucket before relying on it.

#### AxiomBackupVerifyFailed

The backup may be corrupt, tampered with or unreadable. Do not delete older backups.
1. Run `axiom-admin verify <archive> --identity <key> --require-signature` again to see the error code.
2. Take a new backup and verify it.
3. Treat a signature failure as a security incident ([secrets.md](../deployment/secrets.md) §6, compromised keys).

#### AxiomAuditChainBroken

An audit event or checkpoint was edited, removed or replaced, the external copy disagrees with the database, or verification could not run. Treat it as a security incident.
1. Rerun `axiom-admin audit-verify --segments --report <file>`. The report lists every problem with its `kind` (`modified`, `broken_link`, `missing`, `truncated`, `history_rewritten`, `checkpoint_deleted`, ...) and `first_bad_seq`. See [audit.md](audit.md) §6.
2. Preserve the database as it is (take a backup) before anything else. Do not purge.
3. The external locked bucket is the reference: `axiom-admin audit-export <dir>` (from the bucket) and `scripts/audit_verify_standalone.py <dir> --public-key <key>` on a separate machine.
4. A restore from backup also shows as `truncated` or `checkpoint_deleted`: check the change log before escalating.
5. Review who has the database owner role and the audit signing key.

#### AxiomAuditCheckpointFailed

The hourly `axiom-admin audit-checkpoint` failed, or has not succeeded in 3 hours. Events after the last checkpoint could be removed without detection until one succeeds.
1. Run `axiom-admin audit-checkpoint` by hand; the error code says why.
   - `audit_chain_broken`: the chain no longer matches the last checkpoint. Follow AxiomAuditChainBroken.
   - `audit_key_missing` (or a settings error naming `AXIOM_AUDIT_SIGNING_KEY`): the signing key is not in `/etc/axiom/audit.env`, or is not valid.
   - `offsite_*`: the locked bucket is unreachable, refused the write, or has no Object Lock. An unsafe bucket stops the run before signing; if only the copy failed, the checkpoint stays in the database and the next run copies it.
2. Check the timer: `systemctl list-timers axiom-audit-checkpoint.timer`.

#### AxiomAuditWriteFailures

1. Changes committed but their audit events were not written. The API's `audit event not written` lines hold the action and `request_id`.
2. Fix the cause, usually the database.
3. Record the gap in your incident log: those actions have no audit event.

#### AxiomAuthenticationAbuse

This covers `AxiomSignInFailuresHigh`, `AxiomSignInLockouts`, `AxiomServiceTokenRejected`, `AxiomPermissionDenialsHigh` and `AxiomRateLimitedHigh`.

1. **Sign-in failures:** `sum by (reason) (increase(axiom_auth_failures_total{kind="sign_in"}[15m]))`.
   - `expired` or `wrong_browser` from one address suggests replayed callbacks.
   - `not_allowed` means identities without a verified address in `AXIOM_OIDC_ALLOWED_DOMAINS`.
   - `provider_error` points at the identity provider.
   - The proxy's `axiom_json` log has the client addresses.
2. **Service token rejected:** only the web server holds the token.
   - Something else on the host is calling the API on loopback, or the web server's token is out of date after a rotation.
   - Find the caller: `ss -tnp` shows connections to port 8000.
3. **Permission denials:** the audit trail has the `denied` events with user ids and targets.
4. Block at the proxy or the identity provider if an address or account is hostile.

#### AxiomHighResourceUse

1. API memory: a restart frees it. Look for large responses in the `request` lines.
2. Runner memory is the runner process itself; jobs have their own cgroup limits.
3. Host CPU or memory: compare the sum of job limits (`AXIOM_JOB_MEMORY_MB` × slots, `AXIOM_JOB_CPUS`) with the host.
4. File descriptors: raise `LimitNOFILE` or find the leak (`ls /proc/<pid>/fd`).

## 6. Setting it up

1. **Metrics token.** Generate at least 32 random characters, for example `openssl rand -hex 32`. Set it as `AXIOM_METRICS_TOKEN` or `AXIOM_METRICS_TOKEN_FILE` for the API, and write the same value to Prometheus's token file (mode 0600, owned by prometheus).
2. **Prometheus.**
   - Copy `prometheus.yml` and `rules/axiom-rules.yml`, and replace the addresses.
   - List every API host.
   - Install `node_exporter` on every API and runner host.
   - Run `promtool check config` and `promtool test rules`.
3. **Alertmanager.** Copy `alertmanager.yml`. Put each receiver's URL in the file named by its `url_file`, and map the owners to your teams.
4. **Grafana.** Copy the provisioning files and `dashboards/axiom-overview.json`, and point the data source at Prometheus.
   - The dashboard has a headline row and then rows for the API, the database, jobs and runners, and storage and resources.
   - API restarts are marked as annotations.
5. **Schedules.** Install `deploy/monitoring/systemd/axiom-backup.{service,timer}`, `axiom-audit-checkpoint.{service,timer}` and `axiom-audit-verify.{service,timer}`, then `systemctl enable --now axiom-backup.timer axiom-audit-checkpoint.timer axiom-audit-verify.timer`.
   - The checkpoint unit reads the audit signing key and bucket credentials from `/etc/axiom/audit.env` (root-only); see [audit.md](audit.md) §8.
   - The unit backs up, copies off-site and prunes ([backup-and-recovery.md](backup-and-recovery.md)). Check contents with the monthly restore drill (`deploy/backup/restore-drill.sh`) on another machine, with the backup private key.
6. **Proxy logs.** The nginx example writes `/var/log/nginx/axiom-access.log` in the `axiom_json` format.
7. **Probes.** Use `/api/v1/live` for liveness and `/api/v1/ready` for readiness, with a probe timeout above `AXIOM_READY_TIMEOUT_S`.
8. **Test an alert** after set-up: stop one runner of a pool that has queued jobs, and expect `AxiomNoRunnerForQueuedJobs` after 5 minutes.

## 7. Restart detection

- **API restarts.** `process_start_time_seconds` changes, which raises `AxiomApiRestarted` (info, with a dashboard annotation) or `AxiomApiRestartLoop`.
- **Runner restarts.** Each start registers a new runner row, counted in `axiom_runner_starts_last_hour` (`AxiomRunnerRestartLoop`).
- **Runner crashes.** A runner that dies without a clean stop is reported as `lost` for an hour (`AxiomRunnerLost`).
- **Job recovery.** After a restart, jobs the dead runner held are marked interrupted by recovery (ADR-015).

## 8. Limitations

- **Runner figures are reported, not observed.** They come from the runners' own rows, which the worker database role can write. A job that gained native code execution in that role could forge them. The API validates what it exports (numbers and short names only), so forged rows cannot inject series, but the values themselves are not proof.
- **Some figures are 15-minute windows,** read from the jobs table at each scrape. They are exact for that window; they are not counters.
- **Memory, file-descriptor and thread series are Linux-only** (`/proc`). On other systems they are left out.
- **Failures that cannot reach the database are not recorded** as maintenance results. This covers a backup that failed because the database was down, and a verification on a machine without database access. The "too old" and "never" alerts cover them.
- **Thresholds are starting points** for one assumed workload. Tune them after a few weeks of data.
- **No tracing spans.** Logs join through `trace_id`, but there is no OpenTelemetry tracing (ADR-027, alternatives).
