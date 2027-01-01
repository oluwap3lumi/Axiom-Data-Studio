# Axiom Data Studio — Progress Log

Only items verified by executed checks are ticked. `[~]` = partially done (gap stated). `[ ]` = not done.

## Current phase

**P0–P7 approved by the owner. P8 (enterprise extension):** P8.1–P8.5 are implemented; P8 awaits the owner's review. Sessions 17–20 added go-live hardening (ADR-018 to ADR-026), production observability (ADR-027), backups and disaster recovery (ADR-028) and audit tamper evidence (ADR-029). Owner decisions for P8: Docker test services locally and in CI, new CI jobs on Linux only, five slices in order (1 sign-in/roles/audit, 2 PostgreSQL + object storage + backups, 3 worker pools, 4 read-only connectors + secrets, 5 observability/signing/load/deployment review); model serving, dbt/Dagster and a plugin SDK left out unless a concrete need arises.

## Session 20 — 2027-01-01 (audit logging and tamper evidence: ADR-029)

The owner asked for stronger audit logging and tamper evidence. The requirements:
- complete coverage of security-sensitive events, with no bypassing operations;
- no secrets in events;
- hash and link verification that detects missing, modified and reordered events;
- periodic signed checkpoints and an independent external append-only destination;
- history that users, workers and operators cannot modify;
- restricted audit administration;
- protected exports and reports;
- retention;
- verification independent of the UI;
- alerts.

Decision record: [ADR-029](adr/ADR-029-audit-tamper-evidence.md). Guide: [operations/audit.md](operations/audit.md). It includes trust boundaries that separate hash-chain integrity from protection against a fully privileged operator. Migration `0019_audit_checkpoints` adds a table and triggers and changes no rows. No new dependency.

- [x] **Coverage.**
  - Events for sign-in lock-outs (pseudonymised address) and for row-data and document reads (`DATA_READ_ROUTES`).
  - Newly audited commands: `backup-pull`, `keys-escrow`, `keys-recover`, `audit-verify` and `axiom-migrate`.
  - Every admin event records the operator and host. Refused account commands are recorded as `denied`.
  - Targets are masked and bounded.
  - A test requires every `axiom-admin` command to be classified as read-only or audited.
- [x] **Append-only tables.** Triggers refuse `UPDATE`, `DELETE` and `TRUNCATE` on `audit_events` and `audit_checkpoints`, even for the owner. The only exception is a transaction-local purge switch, on PostgreSQL only. The app role has `SELECT, INSERT`; the worker role has nothing.
- [x] **Signed checkpoints** (`audit-checkpoint`, hourly).
  - They use their own key, `AXIOM_AUDIT_SIGNING_KEY`. It must differ from the API's key, and the API's key is not trusted for checkpoints in server mode.
  - A checkpoint refuses to sign a broken chain.
  - Checkpoints and JSON Lines segments are copied to a separate S3 Object Lock bucket (`AXIOM_AUDIT_S3_*`, the generalised `Offsite`). Copies are never replaced. The application and backup buckets are refused.
- [x] **Verification.**
  - `audit-verify` reports every problem by kind, with exit codes 0/1/2. It compares against the external copy, and `--segments` downloads every segment.
  - `--report` writes a signed report to a new owner-only file. `--archive` verifies an export without a database.
  - `scripts/audit_verify_standalone.py` needs only `cryptography`.
  - `audit-export` writes a new owner-only directory.
- [x] **Retention.** `audit-purge` is a dry run by default, with a minimum of 30 days. It removes events only up to a trusted checkpoint that is stored externally with its segment.
- [x] **Monitoring and deployment.**
  - Alerts `AxiomAuditCheckpointFailed`, `AxiomAuditCheckpointTooOld` and `AxiomAuditCheckpointNeverRun`, with promtool tests and a runbook.
  - The `axiom-audit-checkpoint` systemd units; the verify unit now uses `--segments`.
  - `deploy/audit/`: AWS writer and reader IAM, bucket policy, Object Lock and lifecycle examples.
- [x] **Docs.** Updated: the audit guide, ADR, README, server review and checklist, PostgreSQL guide (grants, migration 0019), threat model (ADR-029 table, open items 5 and 6), secrets inventory, `.env.example` and the CHANGELOG (breaking changes listed).
- Defects found while testing:
  - Target masking hid the backup key `signature_trusted`. It was renamed `trusted_signer` rather than weakening the mask.
  - Trusted keys fell back to deployment keys even when audit keys were configured.
  - `test_admin_pool_commands_are_audited` expected the old `set-pool` target, without operator and host. The test was updated.

### Commands executed and results (ADR-029)

| Command | Result |
| --- | --- |
| `uv run pytest` (full, SQLite, Windows) | 938 passed, 96 skipped, 1 failed (`test_admin_pool_commands_are_audited`, expected change, test updated; `test_worker_pools.py` then 6 passed) |
| `uv run pytest` (full) on PostgreSQL + SeaweedFS | 947 passed, 87 skipped, 1 failed (the same test); then `test_worker_pools.py` + `test_audit_trail.py` on PostgreSQL + S3: 17 passed, including the live Object Lock test |
| `AXIOM_TEST_SERVICES=1 pytest tests/integration/test_postgres_hardening.py` (TLS PostgreSQL) | 39 passed; the app role is refused truncate, update, delete, disabling triggers and the purge switch |
| Audit, rate-limit and server-mode audit tests in the Linux container (Debian 12, unprivileged) | 20 passed, 1 skipped (the live test needs PostgreSQL + S3) |
| ruff check / format (395 files), mypy strict (211 files) | clean |
| `bash scripts/check-monitoring.sh` | all checks passed (new checkpoint alert tests included) |
| systemd-analyze verify (audit-checkpoint, audit-verify, backup units; Debian 12) | exit 0 |
| `scripts/release.py --allow-dirty` + `scripts/release_smoke.py` | release smoke test passed |
| web lint/typecheck/test | not run (no web changes) |

### Known limitations (ADR-029)

- Events written after the last checkpoint can be removed undetected until the next checkpoint. The evidence RPO is the checkpoint interval (1 h).
- Whoever controls the database, the audit key and the bucket account together can rewrite history undetectably. On a single machine, root can read the audit key.
- `audit-checkpoint` checks only the events since the previous checkpoint. Earlier tampering is found by `audit-verify`.
- AWS policies and Object Lock were tested only against SeaweedFS.
- Audit writes are best effort (counted and alerted).
- Local mode records only CLI events. Service-token 401s and per-user 429s are metrics only. Runner and scheduler actions are not audit events.
- Denied requests carry path ids but no resolved `project_id`.
- A restore from backup is reported as `truncated` or `checkpoint_deleted` (documented).
- Checkpoint times come from the host clock, not a trusted timestamp.

### Next task

The owner deploys the audit key and the locked bucket on infrastructure the database administrators do not control. They then run the first `audit-checkpoint` and `audit-verify --segments`, and the ADR-028 restore drill. P8 still awaits the owner's review.

## Session 19 — 2027-01-01 (encrypted backups and disaster recovery: ADR-028)

The owner asked for production-grade encrypted backups and disaster recovery:
- encryption before data leaves the process, with keys kept apart from archives;
- independent signatures, checked before restore; tampered and unsigned archives refused;
- safe extraction and protected plaintext;
- metadata-object consistency, scheduling, retention and RPO;
- deletion protection and off-site copies;
- clean-environment restore with verification, and audit.

Decision record: [ADR-028](adr/ADR-028-backup-disaster-recovery.md). Guide and runbook: [operations/backup-and-recovery.md](operations/backup-and-recovery.md). No new dependency, no migration, and the archive and encryption formats are unchanged. **Disaster recovery is shown to work only in the test environments below; it is operational for a deployment only after its own restore drill succeeds there.**

- [x] **Detached archive signature** `<archive>.sig.json` (Ed25519, subject `backup-archive`, bound to the inner manifest). It is checked before decryption and needs no private key.
- [x] **Restore requires a trusted key** (`--public-key`; `--allow-unsigned` is explicit and audited). `verify --require-signature` works without the identity.
- [x] **Fail-closed defaults.** Server mode `auto` refuses unencrypted backups. No-clobber publish: archives are read-only and `backup_exists` stops a run that would overwrite one. Dated names when a directory is given.
- [x] **Plaintext staging** in private 0700 directories (`AXIOM_BACKUP_WORK_DIR`), removed on success, failure and SIGTERM. Stale directories are swept (POSIX: dead pid and same owner; Windows: 24 h).
- [x] **Stricter zip checks:** duplicate names, links, directories, devices, encrypted members, unknown compression and oversize members are refused. Free space is checked before restore.
- [x] **Recovery manifest section**, and a post-restore check (`recovery.py`, `axiom-admin recovery-check`): schema head, FK orphans, audit chain, counts, object checksums. `restore_check_failed` if any fails.
- [x] **Retention:** `axiom-admin backup-prune`, GFS 3/7/5/12; it deletes only with `--confirm`.
- [x] **Off-site copies** (`backup_offsite.py`, `AXIOM_BACKUP_S3_*`):
  - commands: push, list, pull, check;
  - only encrypted archives; versioning required;
  - Object Lock applied and read back; never replaced; downloads re-hashed;
  - SSE required in server mode.
- [x] **Audit and monitoring:**
  - audit events for backup, verify, restore, push, prune and recovery-check (operator and host);
  - `ops_runs` task `backup_offsite`;
  - alerts `AxiomBackupOffsiteFailed` and `AxiomBackupOffsiteTooOld`, with rule tests and runbook sections.
- [x] **Deploy files:**
  - the systemd unit now backs up, pushes and prunes;
  - `deploy/backup/`: restore drill script, Windows scheduled task, AWS IAM, Object Lock, lifecycle and bucket-policy examples.
- [x] **Docs:**
  - the guide (contents, keys, consistency, schedules, retention, RPO/RTO, checks, restore runbook, drill, compatibility, error codes);
  - README, INSTALL, server review and checklist, PostgreSQL guide, secrets inventory (`secrets-check` now lists the off-site credentials), threat model (ADR-028 table, open item 1), `.env.example`, CHANGELOG (breaking changes listed).
- Defects found while testing ADR-028:
  - Python's `zipfile` clears the encrypted flag on write, so the test patches the bytes.
  - The Windows stale sweep skipped everything because the pid check always reported alive. The pid check is now POSIX only.
  - The same-bucket settings check ignored the endpoint under server storage.
  - The secrets inventory lacked the off-site credentials; found by `test_every_secret_setting_is_in_the_inventory_and_the_guides`.

### Commands executed and results (ADR-028)

| Command | Result |
| --- | --- |
| `uv run pytest` (full, SQLite, Windows) | 928 passed, 90 skipped, 1 failed (secrets inventory, fixed; the test then passed) |
| `uv run pytest` (full) on PostgreSQL + SeaweedFS | 936 passed, 82 skipped, 1 failed (the same test, fixed); then `test_secret_management.py` + `test_disaster_recovery.py` on PostgreSQL + S3: 42 passed, 7 skipped |
| Backup, DR, retention and signing tests in the Linux container (Debian 12, unprivileged, SQLite) | 25 passed, 1 skipped (the live drill needs PostgreSQL + S3) |
| Live drill test (PostgreSQL + S3 source → COMPLIANCE-locked off-site copy; deletion refused by the storage → pull → verify → restore into a new database and prefix → checks → API serves the data) | passed (24.6 s) |
| Manual drill with the CLI and `deploy/backup/restore-drill.sh` (synthetic 200,000-row dataset, 16 MB encrypted archive, SeaweedFS with Object Lock) | backup + push 6.8 s; drill ok in 13 s (pull 5 s, verify 3 s, restore + full check 5 s); 5 objects checked, no problems; restored dataset versions and artifacts identical to the source; work directory empty |
| ruff check / format (388 files), mypy strict (208 files) | clean |
| shellcheck `deploy/backup/restore-drill.sh` and `scripts/*.sh` | clean |
| systemd-analyze verify `axiom-backup.service` / `.timer` (Debian 12) | exit 0 |
| `bash scripts/check-monitoring.sh` | all checks passed |
| web lint/typecheck/test | not run (no web changes) |

CI for ADR-028:
- `b345c3f`, run 53185236019: 8 of 10 jobs passed. Both release-package jobs failed: `scripts/release_smoke.py` asked for the signing key before anything had created it in the fresh workspace.
- Fixed in `0734427` (the backup now runs first). Run 53187203176: **all ten jobs passed**.
  - Python on Ubuntu: 943 passed, 76 skipped.
  - Python on Windows: 930 passed, 89 skipped.
  - Server storage on PostgreSQL + S3: 951 passed, 68 skipped. This includes the live disaster-recovery drill.
  - Server mode services: 64 passed, 9 skipped.
  - Release packages: passed on both operating systems.

### Known limitations (ADR-028)

- Plaintext staging is removed by an ordinary delete. On SSDs and copy-on-write filesystems the blocks may remain; use an encrypted volume.
- AWS policies and Object Lock were tested only against SeaweedFS, not AWS. Geo-separation of the off-site bucket cannot be checked by Axiom.
- There is no point-in-time recovery: the RPO is the backup interval.
- Each backup is a full copy.
- Restores of large data volumes are untested; the RTO target (4 h for about 50 GB) is an estimate until measured.
- The drill result is not exported to monitoring.
- Audit writes during backup and restore are best effort: reported as `audited: false` when the database is unreachable.
- Archives from before ADR-028 have no outer signature; they rely on the inner one.
- A backup on POSIX running longer than 1 h is swept only if its process is dead; on Windows a 24 h age is used.

### Next task

The owner runs `deploy/backup/restore-drill.sh` on their own infrastructure (off-site bucket with Object Lock, scratch database and bucket) and records the measured RTO. Until then, disaster recovery is not operational for that deployment.

## Session 18 — 2027-01-01 (production observability: ADR-027)

The owner asked for production observability: structured logs with correlation ids and no secrets, standardised metrics, liveness/readiness/dependency checks, protected `/metrics`, actionable alerts without duplicates, documented severity/ownership/response, Prometheus and Grafana integration, and restart detection. Decision record: [ADR-027](adr/ADR-027-production-observability.md). Guide: [operations/observability.md](operations/observability.md). No new dependency. Axiom is still **not** claimed to be production ready.

- [x] **Correlation ids.** `trace_id` from nginx `X-Request-ID` (forwarded by the BFF) or W3C `traceparent`, else new; returned as `X-Trace-ID`; stored on queued jobs (`jobs.trace_id`) and set in the runner and job process. Log lines carry `project_id` when known. nginx `axiom_json` access log with the same id.
- [x] **Redaction.** Sensitive field names masked; signed-URL parameters, bearer/basic credentials and URL passwords rewritten in every line (`observability.redact_text`). Slow statements (`AXIOM_DB_SLOW_QUERY_MS`) logged with type and duration only.
- [x] **Metrics** (`axiom_api/telemetry.py`, `fleet.py`): DB statement latency, errors by kind, pool use; object-store requests/latency/failures; auth failures by kind and fixed reason; sessions and active users; job failures, retries and durations (15-minute windows); runners up/lost, slots, busy slots, starts, per-runner CPU/memory/counters; last backup, backup verification and audit verification; dependency health and check latency; standard `process_*` series and start time (restart detection). `/metrics` answers when the database is down (`axiom_metrics_database_ok 0`, database series omitted).
- [x] **Runner registry and maintenance results** through the database (migration `0018_observability`: `runner_instances`, `ops_runs`, `jobs.trace_id`, two indexes). The worker role may write `runner_instances` only. Runner-reported values are validated before export.
- [x] **Health.** `GET /api/v1/live`; `/ready` checks in parallel with a per-check timeout (`AXIOM_READY_TIMEOUT_S`) and at most 4 in flight per dependency, with per-dependency latency; runner availability reported, not required.
- [x] **Monitoring examples** in `deploy/monitoring/`: Prometheus scrape config (token file), 56 rules in 9 groups (47 alerts, 9 recording rules) with 18 promtool unit tests, Alertmanager routes and inhibitions with 6 route tests, a generated Grafana dashboard (29 panels, `scripts/build_grafana_dashboard.py`), systemd timers for backups and audit verification. `scripts/check-monitoring.sh` validates them (images pinned by digest); CI job `monitoring` also runs `scripts/ci-monitoring-e2e.sh` (Prometheus scraping a live API).
- [x] **Docs:** the operations guide (logs, health, metrics catalogue, SLOs, alert table with severity and owner, response procedure per alert, setup, restart detection, limitations); README, `.env.example`, server review and checklist, PostgreSQL migration list, threat model (ADR-027 table), CHANGELOG. A test checks that every alert has the labels, a runbook anchor that exists in the guide, and a row in the alert table.
- Defects found while testing ADR-027: the readiness guard first refused concurrent probes (now a per-dependency in-flight limit); lost runners would have been counted for 24 h (now 1 h); the promtool tests needed samples within the 5-minute lookback; the dashboard's stat tiles showed green or red for "no data" (now neutral, with explicit "not run" and "never" states); the guide referenced a non-existent `keygen --kind token` option and an unknown setting name (corrected); the new runbook test found 9 alerts missing from the guide's table (added).

### Commands executed and results (ADR-027)

| Command | Result |
| --- | --- |
| `uv run pytest` (full, SQLite, Windows) | 915 passed, 89 skipped |
| `uv run pytest` (full) on PostgreSQL + SeaweedFS (`deploy/test/compose.yaml`) | 923 passed, 81 skipped |
| `tests/unit/test_telemetry.py` + `tests/integration/test_observability.py` in the Linux container (Debian 12, unprivileged) | 36 passed, 0 skipped |
| ruff check / format (379 files), mypy strict (204 files) | clean |
| web lint, typecheck, test (52) | clean, 52 passed |
| `bash scripts/check-monitoring.sh` (promtool 3.5.0 config/rules/tests, amtool 0.28.1 config and routes) | all checks passed |
| systemd-analyze verify of the 4 monitoring units (Debian 12) | exit 0 |
| Local equivalent of the CI end-to-end check (API + Prometheus in one network namespace) | every series scraped, 9 rule groups, `AxiomBackupNeverSucceeded` pending, wrong token refused, token absent from the API log |
| Grafana 12.1.0 with the provisioned dashboard | rendered; tiles checked by eye |

CI for ADR-027 (`3738c99`, run 53162350635): **all ten jobs passed**, including the new `Monitoring rules + scrape` job:
- Python on Ubuntu: 929 passed, 75 skipped. Python on Windows: 916 passed, 88 skipped. Server storage on PostgreSQL + S3: 937 passed, 67 skipped. Server mode services: 64 passed, 9 skipped.
- Monitoring: `check-monitoring.sh` passed; end to end, Prometheus scraped the live API (`up` 1, the wrong-token job 0, database dependency up, process and HTTP series present), loaded 9 rule groups, and held `AxiomBackupNeverSucceeded` pending.

### Known limitations (ADR-027)

- Runner figures are self-reported by the worker role: validated, not proof.
- `*_last_15m` series are window gauges computed from job rows, not counters.
- Process memory and file-descriptor series exist only on Linux.
- A failure that cannot reach the database is not recorded; staleness alerts cover it.
- Thresholds and the 99.5% SLO are starting assumptions, not measured on a real workload.
- No OpenTelemetry spans; correlation is by `trace_id` in logs and jobs.
- The backup timer does not verify backups (verification needs the offline identity).
- Alertmanager grouping and inhibition are checked by config and route tests, not by a live notification; receivers are placeholders the operator fills in.

### Next task

The owner reviews ADR-027 and decides between a team deployment (server-review checklist, now including monitoring) and staying local-only.

## Session 17 — 2026-12-30/31 (go-live hardening: ADR-018 to ADR-026)

The owner asked what remained before Axiom goes live, then asked for the in-repo blockers to be closed, and then for production HTTPS and reverse-proxy security. Items that depend on outside infrastructure (an external audit store, IdP single sign-out, HSM/KMS) are documented, not imitated. Axiom is **not** claimed to be production ready: see the threat model's open items and the limitations below.

- [x] **Fix: creating documents from a large dataset stopped the app** (`65b00b6`). Text files are now staged before the write transaction, and the runner survives a locked database during recovery. Regression tests: `test_dataset_documents_stage_text_without_holding_the_write_lock` (fails on the old code) and `test_periodic_recovery_survives_a_locked_database`.
- [x] **ADR-018 Linux job memory limits with cgroup v2** (`7f2cdc0`).
  - Each job gets its own cgroup with `memory.max`, no swap and `oom.group`; peak memory comes from `memory.peak`, and an OOM kill is reported as `memory_limit_exceeded`.
  - Setting `AXIOM_JOB_CGROUP=auto|required|off`. `required` refuses to start without a delegated cgroup, and a job that cannot be placed fails closed (`memory_limit_unavailable`).
  - Native thread pools are capped and `MALLOC_ARENA_MAX=2` is set.
  - This fixes the Linux CI failures since the move to 4-vCPU runners: `RLIMIT_AS` counted reserved address space, measured at VmPeak 3.97 GB against VmHWM 0.31 GB on 8 CPUs.
- [x] **ADR-019 rate limits and sign-in lock-out** (`d6672d4`).
  - Per-user read/write token buckets, plus a per-address sign-in bucket.
  - An address is locked out for 15 minutes after 10 failed sign-ins.
  - The client address comes from the BFF via `AXIOM_TRUSTED_PROXY_HOPS`, and the API accepts it only with the service token. `429` responses carry `Retry-After`. Metrics and redacted logs.
- [x] **ADR-020 encrypted backups** (`d6672d4`): `backup-keygen`; X25519 + HKDF-SHA256 + AES-256-GCM STREAM over the signed zip; `AXIOM_BACKUP_ENCRYPTION=required` fails closed; `verify` and `restore` take `--identity`.
- [x] **ADR-021 HTTPS and the reverse proxy** (this commit).
  - Shipped `deploy/nginx/` (config plus TLS, header and proxy snippets), tested by running it in Docker.
  - Both servers require an https-origin `AXIOM_PUBLIC_URL`; loopback http needs `AXIOM_ALLOW_LOOPBACK_HTTP=1`.
  - The web server's proxy hook (`src/proxy.ts`) redirects or refuses requests that did not arrive over https through the trusted proxy, and sends HSTS (`AXIOM_HSTS_*`). An https address needs `AXIOM_TRUSTED_PROXY_HOPS ≥ 1`.
  - The BFF never proxies `metrics`, and the API refuses a metrics token equal to the service token.
  - uvicorn runs with `proxy_headers=False`.
  - Guide: `docs/deployment/https-reverse-proxy.md`.
- Defects found by the new nginx test before commit: a duplicate `proxy_read_timeout` (nginx refused the config), and `^~` prefixes that stopped the metrics block from matching, so `/api/axiom/metrics` reached the upstream. Both are fixed, and the test covers them.

- [x] **ADR-022 OpenID Connect hardening.**
  - Administrators need a grant bound to their account (migration `0017_admin_grants`) as well as a verified address on `AXIOM_ADMIN_EMAILS`. `AXIOM_ADMIN_PROVISIONING=sign_in|cli`.
  - Accounts are (issuer, subject) and are never linked by e-mail; member invitations refuse shared addresses.
  - `axiom-admin` gains `users`, `admins`, `user-disable`, `user-enable`, `sessions-revoke`, `admin-grant`, `admin-revoke` and `project-owner` (ownerless projects only).
  - A completed sign-in ends the browser's previous session (session fixation). Removing a domain ends its sessions.
  - Sign-out can end every session (`everywhere`), and then RP-initiated logout at the provider (`AXIOM_OIDC_PROVIDER_LOGOUT`).
  - Token checks: https endpoints, no `kid` only with a single key, `iat` within 10 minutes and not in the future, bounded `sub`/e-mail, non-JSON answers refused.
  - Audit events `account_created`, `admin_grant` and `admin <command>`, with no tokens or claims.
  - Guide: `docs/deployment/oidc.md` (generic provider, Keycloak, untested Entra ID notes).
- [x] **ADR-023 PostgreSQL hardening.**
  - Verified TLS 1.2+ for every connection, loopback included; plaintext only with `AXIOM_DATABASE_ALLOW_LOOPBACK_PLAINTEXT=1` and then explicitly (`ssl_context=False`). Found in review: pg8000 reads "no context" as unverified opportunistic TLS, which the old loopback exemption relied on.
  - `deploy/postgres/provision.sql` (owner, app, worker roles; database and schema; refuses administrator names) and `transfer-ownership.sql` (existing single-role deployments, ownership only).
  - Grants from code (`persistence/pg_roles.py`), applied by `axiom-migrate`: app has DML on everything but only SELECT/INSERT on `audit_events`; worker has no access to identity, session, membership, audit or copilot tables.
  - `AXIOM_DATABASE_MIGRATIONS=external` + `AXIOM_DATABASE_MIGRATION_URL`; start-up refuses superusers, administrative attributes/roles and (external) owners or an outdated schema; `axiom-migrate --check`; advisory lock around upgrades; restore uses the owner and re-grants.
  - Pool/timeout settings (`AXIOM_DATABASE_POOL_*`, `..._TIMEOUT_S`, `..._STATEMENT_TIMEOUT_S`, `..._IDLE_TRANSACTION_TIMEOUT_S`), `application_name` per process, `hide_parameters`, 503 `database_unavailable` for outages, pool exhaustion and timeouts (also `/health`).
  - `axiom-admin database-check`. Guide: `docs/deployment/postgresql.md` (server TLS and `pg_hba`, roles, pools, upgrades, encryption at rest and backups, extensions, RLS analysis, rollback, checklist).
  - The whole PostgreSQL test suite and the load test now run as the least-privilege roles.
- [x] **ADR-024 object storage hardening.**
  - Start-up bucket checks (`S3BlobRemote.verify_bucket`): anonymous list/read, public ACL grants, policy (status API, or the policy itself), public access block, ownership, versioning, default encryption, Object Lock. Each is `ok` / `unsafe` / `unverified` / `info`; `AXIOM_S3_CHECKS=auto|strict`. `axiom-admin storage-check [--other-bucket]`.
  - `AXIOM_S3_SSE` required in server mode; the KMS key ARN is checked per upload; content not encrypted as configured is uploaded again when reused. http only to loopback with `AXIOM_S3_ALLOW_LOOPBACK_HTTP=1`. `AXIOM_S3_VERSIONING=required`.
  - `axiom-admin storage-orphans` / `storage-delete-orphans [--older-than-days] [--confirm]` (`services/storage_gc.py`): grace period (`AXIOM_S3_ORPHAN_GRACE_DAYS`), per-object re-checks, undo by delete-marker removal on versioned buckets, audit event; reused content older than grace/2 is uploaded again so live content never looks old.
  - SDK loggers pinned at WARNING; no presigned URLs (test-enforced); single PUT capped at 5 GiB (`object_too_large`).
  - Examples in `deploy/s3/` (AWS bucket policy, IAM app/maintenance, lifecycle, public access block, default encryption; MinIO policies). Guide `docs/deployment/object-storage.md`.
  - Test services: SeaweedFS with a test-only SSE key and a bucket-scoped identity; the suite and the load test run with SSE-S3 and versioning required.
- [x] **ADR-025 secrets and key lifecycle.**
  - Inventory of every secret and key (`axiom_api/secret_sources.py`, guide `docs/deployment/secrets.md` §1), checked against the guide and `.env.example` by a test.
  - Every secret can be delivered as a file (`NAME_FILE`: absolute path, regular file, not group/other-writable, at most 64 KiB); setting both forms is refused. The web server reads `AXIOM_SERVICE_TOKEN_FILE`.
  - Server mode requires `AXIOM_SECRETS_KEY` and `AXIOM_SIGNING_KEY` and refuses values carrying test markers (`AXIOM_ALLOW_TEST_SECRETS=1` for test suites only). Malformed keys stop start-up in every mode.
  - Connector-secret rotation: `AXIOM_SECRETS_PREVIOUS_KEYS` (keyring by stored key id) and `axiom-admin secrets-rekey` (dry run unless `--confirm`). Signing: `AXIOM_SIGNING_REVOKED_KEYS` and `axiom-admin signatures-resign` (re-hashes content first). Existing formats are unchanged.
  - `axiom-admin keygen`, `secrets-check`, `keys-escrow` / `keys-recover` (escrow to a recipient separate from the backup recipient).
  - Log redaction of configured secret values (`RedactingFormatter`); workspace key files must be owner-only on POSIX (`axiom_engine/keyfiles.py`).
  - Cryptography review in the guide §7: AES-256-GCM random 96-bit nonces with AAD binding (tested over 2000 encryptions), backup STREAM nonces, Ed25519 domain separation.
- [x] **ADR-026 job execution hardening.**
  - seccomp-bpf filter on every job thread (`axiom_runner/seccomp.py`, x86_64 and aarch64, numbers checked against the kernel headers): no new processes, namespaces, `ptrace`, mounts, `bpf`, `io_uring`, keyrings, modules; IPv4/IPv6 sockets only.
  - Fixed: Landlock was applied after the cancellation listener thread started, leaving that thread unrestricted. The sandbox now needs a single-threaded process. `/etc` is granted entry by entry; job processes are not dumpable and write no core dumps.
  - Per-job `pids.max`, `cpu.max` and staging-disk limits (`AXIOM_JOB_MAX_TASKS`, `AXIOM_JOB_CPUS`, `AXIOM_JOB_DISK_MB`); per-project running-job cap per pool (`AXIOM_MAX_JOBS_PER_PROJECT`, advisory lock on PostgreSQL).
  - Server mode requires process isolation, `required` sandbox and cgroup; runner host checks (`axiom_runner/hardening.py`, `axiom-runner --check`); job results without a Landlock + seccomp report are discarded.
  - Cleanup of a dead runner's staging (owner records in `<home>/staging-owners`) and job cgroups; staging removal survives permissions a job removed.
  - `deploy/runner/` (systemd unit per pool, `provision-pool.sh`, env examples, nftables example); guide `docs/deployment/runner.md`; CI step `scripts/ci-runner-service.sh` runs the unit under systemd with a real import job and tests the egress rules.
- Defects found while testing ADR-026: the pre-sandbox listener thread (above); systemd 252 has no `@sandbox` system-call group, so `SystemCallFilter=@system-service` alone would have blocked Landlock and seccomp in every job (the unit now lists them by name); `pid_alive` counted unreaped zombies as running.
- Defects found while testing ADR-024: `has()` recognised only botocore's own not-found exception; the policy check trusted "no policy" from providers without a policy-status API (now reads the policy itself).
- Defects found while testing ADR-023: the test container's loopback "plaintext" connection actually negotiated unverified TLS (above); `CREATE DATABASE` / `ALTER SYSTEM` probes needed autocommit to test the privilege rather than the transaction rule; an API started before any grants got a raw permission error, now an explanation.
- Defects found while testing ADR-022: the job project-scope guard refused the new table until it was classified (it now sits with the other account tables, invisible to jobs), and the browser sign-out test needed the exact button name and Keycloak's confirmation step.

### Commands executed and results (Windows 11, this computer)

| Command | Result |
| --- | --- |
| `uv run ruff check .` / `uv run ruff format --check .` | clean / 337 files formatted |
| `uv run mypy` | no issues in 190 source files |
| `uv run pytest` | 688 passed, 33 skipped (Docker/PostgreSQL/S3/Linux-only tests) |
| `AXIOM_TEST_SERVICES=1 uv run pytest tests/integration/test_nginx_proxy.py` | 15 passed (`nginx:1.28-alpine`, shipped config unchanged) |
| `AXIOM_TEST_SERVICES=1 uv run pytest tests/integration/test_keycloak.py` | 2 passed |
| `corepack pnpm lint` / `typecheck` / `check:types` / `test` / `build` | clean / clean / in sync / 52 passed / built (`ƒ Proxy (Middleware)` listed) |
| `corepack pnpm test:e2e:server` (Keycloak from `deploy/test/compose.yaml`) | 2 passed |
| ADR-022: `uv run pytest` (full, SQLite) | 721 passed, 35 skipped |
| ADR-022: `tests/integration/test_identity.py` on SQLite / on PostgreSQL + S3 (Docker) | 33 passed / 33 passed |
| ADR-022: storage, identity, server-mode, Keycloak and backup tests on PostgreSQL + S3 with Keycloak | 92 passed, 1 failed (a test-setup issue: the CLI test did not pass the database URL; fixed, then 33/33) |
| ADR-022: `AXIOM_TEST_SERVICES=1 pytest tests/integration/test_keycloak.py` (Keycloak 26.8.4, real tokens) | 4 passed (incl. provider logout ending Keycloak's session; admin grant bound to Keycloak's subject; disable/enable) |
| ADR-022: `corepack pnpm test:e2e:server` after rebuilding | 2 passed (sign-out through Keycloak's confirmation page) |
| ADR-022: web `lint` / `typecheck` / `check:types` / `test` / `build`; mypy (193 files); ruff | all clean |
| Built web server in server mode, probed with curl | plain http → 308 to `https://axiom.example.org/…`; spoofed Host → canonical redirect; http POST → 403 `https_required`; HSTS only on https; `/api/axiom/metrics` refused |
| ADR-023: `uv run pytest` (full, SQLite) | 760 passed, 69 skipped |
| ADR-023: `uv run pytest` (full) on PostgreSQL 18.7 + S3 as the app role, `external` migrations | 763 passed, 66 skipped |
| ADR-023: `AXIOM_TEST_SERVICES=1 pytest tests/integration/test_postgres_hardening.py` (TLS-only PostgreSQL in Docker, real `provision.sql`) | 34 passed |
| ADR-023: `tests/unit/test_database_hardening.py` | 39 passed |
| ADR-023: `scripts/load_test.py --users 5 --duration 30 --rows 5000 --max-error-rate 0` (2 APIs as app role, 2 runners as worker role) | 52 requests, error rate 0.0, `/metrics` ok |
| ADR-023: ruff, mypy (194 files), `pnpm check:types` (regenerated), web typecheck / lint / test (52) | all clean |
| ADR-024: `uv run pytest` (full, SQLite) | 797 passed, 74 skipped |
| ADR-024: `uv run pytest` (full) on PostgreSQL 18.7 + SeaweedFS 4.59 with SSE-S3 and versioning required | 819 passed, 66 skipped |
| ADR-024: `tests/integration/test_object_storage_hardening.py` (SeaweedFS) | 5 passed |
| ADR-024: `tests/unit/test_object_storage_hardening.py`, `test_s3_examples.py`, `test_server_storage_config.py` | 34 / 13 / 23 passed |
| ADR-024: `scripts/load_test.py --users 5 --duration 30 --rows 5000 --max-error-rate 0` (AES256) | 52 requests, error rate 0.0, `/metrics` ok |
| ADR-024: `axiom-admin storage-check --other-bucket …` and `storage-delete-orphans` (dry run) against SeaweedFS with the scoped identity | exit 0; other bucket `denied`; nothing deleted |
| ADR-024: ruff, mypy (196 files), `pnpm check:types` | all clean / in sync |
| ADR-025: `uv run pytest` (full, SQLite) | 848 passed, 80 skipped, 1 failed: `test_isolation.py::test_crash_is_recorded_and_staging_removed` while the PostgreSQL suite ran in parallel; it then passed 4 runs in a row alone (flaky under load, not caused by this change) |
| ADR-025: `uv run pytest` (full) on PostgreSQL 18.7 + SeaweedFS 4.59 | 857 passed, 72 skipped |
| ADR-025: `tests/unit/test_secret_management.py` + `tests/integration/test_key_lifecycle.py` on Windows / in the Linux container | 34 passed, 6 skipped (POSIX modes) / 39 passed, 1 skipped (git scan needs a checkout) |
| ADR-025: `scripts/load_test.py --users 5 --duration 30 --rows 5000 --max-error-rate 0` | 61 requests, error rate 0.0, `/metrics` ok |
| ADR-025: ruff (363 files), mypy (199 files), web typecheck / lint / test (52), `pnpm check:types` | all clean / in sync |
| ADR-025: committed-secret scan of the tracked files and all 51 commits of history | no matches |
| ADR-026: `uv run pytest` (full, SQLite, Windows) | 879 passed, 89 skipped |
| ADR-026: `uv run pytest` (full) on PostgreSQL 18.7 + SeaweedFS 4.59 | 887 passed, 81 skipped |
| ADR-026: full suite in the Linux container (Debian 12, kernel 6.18, Landlock ABI 7) as an unprivileged user, `AXIOM_TEST_REQUIRE_SANDBOX=1` | 889 passed, 79 skipped (kernel cgroup tests need CI) |
| ADR-026: `provision-pool.sh` in the container (create, rerun, bad name, foreign-owned home, `adm` member); `shellcheck`; `systemd-analyze verify` + `security` (systemd 252) | as expected; clean; exit 0, exposure 1.6 |
| ADR-026: `axiom-runner --check` as the pool user in the container | every check ok except `cgroup` (no delegation in the container) and the `no_new_privileges` warning |
| ADR-026: ruff (371 files), mypy (201 files), web typecheck / lint | all clean |
| Linux container (`axiom-lnx`, unprivileged) for ADR-018/019/020 tests | 69 passed, 1 skipped (kernel cgroup test needs CI) |

CI: runs for `a25e48c`, `57dc7c4` and `65b00b6` failed on Linux because of the `RLIMIT_AS` issue that ADR-018 fixes. The runs for `7f2cdc0` and `d6672d4` stayed queued while GitHub Actions reported degraded performance; the first was cancelled by the next push. The run for `586a789` (52858538657) covers ADR-018 to ADR-022 and **passed on all nine jobs**:
- Python on Ubuntu: 721 passed, 35 skipped, with the kernel cgroup test (`test_cgroup_limits_resident_memory_and_is_removed`) run, not skipped.
- Python on Windows: 721 passed, 35 skipped.
- Server storage on PostgreSQL + S3: 724 passed, 32 skipped.
- Server mode services: 30 passed (nginx in Docker, live Keycloak, SQL connectors), 4 skipped (storage tests, which need the storage job); browser sign-in E2E 2 passed; load smoke run.
- Web + E2E on Ubuntu and Windows, release packages on both, dependency vulnerabilities and licenses: all passed.

CI for ADR-023 (`162eef7`, run 52921080366) and ADR-024 (`ae4797e`, run 52927662447): **all nine jobs passed** on both.

CI for ADR-025 (`17b98be`, run 52938260858): **all nine jobs passed**.

CI for ADR-026: the first run (52947753237) failed only in the new systemd step. The CI job driver used TestClient's default `testserver` host, which the API refuses (400); every check and the runner start had passed. After the fix (run 52948973343) **all nine jobs passed**:
- Python on Ubuntu (kernel 7.0, systemd 259): 893 passed, 75 skipped, with the thread-bomb, CPU-throttling and kernel memory tests run, not skipped.
- `scripts/ci-runner-service.sh`: the shipped unit started with every `--check` passing and cgroup controllers `cpu memory pids` delegated. A real import job succeeded inside it with Landlock ABI 8, seccomp on all threads, `memory.max`, `pids.max` = 128 and `cpu.max` = `200000 100000`. Connections from the pool user to 1.1.1.1:443 (systemd `IPAddressDeny`), and under the nftables example to 169.254.169.254:80, 1.1.1.1:443 and 127.0.0.1:22, were refused; other users were not affected.

### Known limitations

- Rate limits are per API process; account lock-out belongs to the identity provider.
- Backup key custody is the operator's. Verify and restore write a temporary plaintext copy.
- Axiom cannot check the TLS settings of proxies it does not ship. There is no TLS between the proxy and the web server, so they must share a host or a private network.
- Certificates, DNS and HSTS preload are the operator's.
- Still open from the threat model: audit forwarding to an external append-only store, back-channel logout from the IdP (an account disabled at the provider keeps its Axiom sessions until idle/maximum expiry unless `axiom-admin user-disable` is run), and HSM/KMS key custody.
- ADR-023: row-level security is not used (design for per-pool roles in the ADR); a compromised job can still read other projects' job tables. Encryption at rest and of database backups is the database operator's; managed-service notes in the guide are untested. `AXIOM_DATABASE_MIGRATIONS` defaults to `startup` for compatibility.
- ADR-024: object keys are global content addresses shared across projects, so the bucket cannot separate projects or worker pools (isolation is Axiom's API and job scope); per-project key namespaces need an owner decision. Tested providers: SeaweedFS (live) and AWS behaviour through a stub; MinIO and AWS commands are from their documentation, untested here. Unversioned buckets cannot undo a deletion that races with an import (reported as `lost`). Existing unencrypted objects are re-encrypted only when reused.
- ADR-025: no HSM/KMS integration (keys are environment values or files read at start); rotation requires restarting the processes; log redaction covers configured values, not secrets that arrive in data; key escrow custody is the operator's.
- ADR-026: the kernel is shared by every pool (no VM or user-space kernel); projects in one pool share its user, blob cache and credentials; pools share the database worker role and the bucket; UDP and destination addresses are restricted only by the unit's `IPAddressAllow=` or the host firewall, which Axiom does not verify; disk use is sampled each heartbeat, not enforced by a quota.
- ADR-022 was tested against Keycloak only. Microsoft Entra ID is documented from its public documentation, not tested; without `email_verified` it cannot use the domain or administrator lists.

### Next task

The owner decides between a team deployment (follow `https-reverse-proxy.md` and the server-review checklist) and staying local-only.

## Session 16 — 2026-12-28 (P8.5: observability, signed outputs, load test, deployment review)

Decision record: [ADR-017](adr/ADR-017-observability-signing-load.md). Deployment review: [deployment/server-review.md](deployment/server-review.md). Threat model updated (P8.5 table; open items 8–11). Owner decisions: built-in observability with no new dependencies, Ed25519 signing with a per-deployment key (release packages not signed), a scripted local load test at 10/25/50 users plus a CI smoke run; plugin SDK left out. No new dependencies.

- [x] **JSON logs** (`AXIOM_LOG_FORMAT`, `AXIOM_LOG_LEVEL`) for API, runner and job processes, with `request_id`, `job_id`, `run_id`. One `request` line per request: method, route template, status, duration. Exceptions are logged as type and frames only, never their message.
- [x] **Readiness** `GET /api/v1/ready`: database, schema at head, object store, signing key; 503 with failed check names.
- [x] **Metrics** `GET /api/v1/metrics` (Prometheus 0.0.4), only with `AXIOM_METRICS_TOKEN` (32+ characters); 404 otherwise; not in the OpenAPI schema. Series: info, HTTP requests and duration by route template, audit write failures, jobs by state/kind/pool, oldest queued age, expired leases, recent queue delay quantiles.
- [x] **Signed outputs** (`axiom_api.signing`, migration `0016_artifact_signatures`):
  - Report render files (JSON, HTML, CSV) are signed by the API route, or by the runner parent after a scheduled render. Job processes never hold the key.
  - Workflow export zips carry `axiom-signature.json`; backups carry `manifest.sig.json`. A backup with an invalid signature is refused by verify and restore.
  - API: `GET /signing-key`, `/artifacts/{id}/signature`, `/artifacts/{id}/verification`; the report-render verify includes per-file signature checks (shown in the Reports page).
  - CLI: `axiom-admin verify` (backup, export, or file + `--signature`, `--public-key`, `--require-signature`) and `axiom-admin signing-key`.
  - Key rotation via `AXIOM_SIGNING_TRUSTED_KEYS`. Backups now also list the connector and artifact signing keys as excluded.
- [x] **Load test** `scripts/load_test.py` (real API and runner processes in server mode on PostgreSQL + S3; simulated signed-in users) and a 5-user smoke run in the CI services job. Results at 10/25/50 users are in the deployment review and `docs/benchmarks/load-test-windows.json`: 0 errors at every level; this 4-core laptop saturates (job queue delay p50 13 s at 10 users, 109 s at 50).
- [x] **Defects found by the load test and fixed:**
  - Jobs that queue a follow-up job (import → profile) computed the global queue number inside the project-scoped session and could collide with another project's (P8.3 regression; unique index violation). Fix: `axiom_api.jobs.NEXT_QUEUE_SEQ` passes the scope filter; regression test added.
  - S3 client connection pool raised from 10 to 32 after pool-full warnings at 50 users.
- [x] **Deployment review**: proxy (TLS, HSTS, rate limits, keep `/metrics` internal), systemd hardening, keys to keep and back up, monitoring and alert expressions, upgrades, load evidence, and a checklist against the threat model's open items.
- [ ] **Not in P8.5**: plugin SDK (left out by the owner), signed release packages, HSM/KMS key custody, a trusted timestamp, OpenTelemetry tracing, a sustained Linux load test, abuse testing (hostile clients, slow requests, very large audit logs). Axiom is **not** claimed to be enterprise ready; the threat model lists what remains open.
- Load runs that did not count: the first full run's 50-user level was invalidated when the computer slept (30,358 s); the script now keeps Windows awake and marks such levels invalid. That run's `profile_run` calls were 422 because the script sent no body (fixed).

### Commands executed and results

Windows 11, Docker Desktop; PostgreSQL 18.7 and SeaweedFS 4.59 test containers.

| Command | Result |
|---|---|
| `uv run ruff check .`; `uv run ruff format --check .` | passed; 324 files formatted |
| `uv run mypy` | no issues in 187 source files |
| `uv run pytest` (SQLite, three parallel parts) | 460 passed; 74 passed, 11 skipped (connector databases); 78 passed, 6 skipped (server storage) |
| The same with `AXIOM_TEST_DATABASE_URL` + `AXIOM_TEST_S3_*` + `AXIOM_TEST_SERVICES=1` (Keycloak deselected; PostgreSQL 18.7 and SQL Server 2025 connector containers running) | 460 passed; 85 passed; 81 passed, 1 failed. The failure was in the new test: its restore target reused the source database, which server storage correctly refuses. Fixed to use an empty database; `test_ops_signing.py` then 5 passed on PostgreSQL + S3 and 5 on SQLite. An earlier attempt at this run was cut off when the session ended; no test databases were left behind |
| New tests | `tests/unit/test_signing.py` 6, `tests/unit/test_observability.py` 5, `tests/integration/test_ops_signing.py` 5, `test_project_scope.py` +1 (queue number) |
| `pnpm check:types` / `lint` / `typecheck` / `test` / `build` | in sync; passed; passed; 30 passed; built |
| `AXIOM_E2E_PROD=1 playwright test p7-reports-schedules p7-accessibility walkthroughs` (after `pnpm build`) | 5 passed; the reports spec now also checks "3 of 3 files signed and unchanged" |
| `pnpm check:licenses`; `uv lock --check` | OK (python 79, npm 357); lock up to date |
| `uv run python scripts/load_test.py --users 10 --users 25 --users 50 --duration 120 --api 2 --runners 4` | 0 errors at each level; full table in the deployment review |
| CI run 52537235590 (commit 864dc7d) | **all 9 jobs passed**. Python on Linux: 612 passed, 18 skipped; on Windows: 613 passed, 17 skipped. Server storage on Linux (PostgreSQL + S3, sandbox required): 616 passed, 14 skipped. Server-mode services on Linux: 13 passed, 4 skipped; **load smoke: 5 users, 58 requests, error rate 0.0, `/metrics` scrape ok**; browser sign-in 2 passed. Web + E2E on both systems, both release packages and supply chain also passed. |

### Next task

P8 is complete pending the owner's review. Publishing, deployment or making the repository public need separate approval.

## Session 15 — 2026-12-25 (P8.4: read-only connectors, secrets, outbound address checks)

Decision record: [ADR-016](adr/ADR-016-read-only-connectors-secrets.md). Threat model updated (P8.4 table; open item 3 lists connector limits). Owner decisions: PostgreSQL + SQL Server, Axiom's own loader (no dlt), secrets encrypted in the database, a generic read-only REST source, watermark-based incremental loads (no log-based change data capture), and acceptance of the SQL Server Developer edition licence for testing only. New dependencies: python-tds 1.17.1 (MIT) and pyOpenSSL 26.5.1 (Apache-2.0). Test-only images: `postgres:18.7` (service `source-postgres`) and `mcr.microsoft.com/mssql/server:2025-CU11-ubuntu-24.04`.

- [x] **Connections** to PostgreSQL (pg8000), SQL Server (python-tds) and JSON REST APIs; tables `connector_secrets`, `connections`, `dataset_sources` (migration `0015_connectors`); job kinds `connector.check` and `connector.load`; API under `/projects/{id}/secrets|connections|dataset-sources`, `/connections/{id}/check`, `/dataset-sources/{id}/runs`.
- [x] **Read-only**: only catalogue queries and generated SELECTs of quoted names; PostgreSQL sessions read-only (tested even with an admin login). SQL Server read-only is advisory (documented).
- [x] **Outbound address checks**: every resolved address checked; Axiom connects to the checked address itself (socket handed to the driver; REST pinned with Host/SNI/certificate on the name); link-local and Axiom's own services always refused; server mode refuses non-global addresses unless `AXIOM_CONNECTOR_ALLOWED_HOSTS` lists them. REST: GET only, JSON only, no redirects, same origin per page, byte/page/row caps.
- [x] **Secrets**: AES-256-GCM bound to secret id and project; key from `AXIOM_SECRETS_KEY` or `AXIOM_HOME/secrets/connector_key`; never returned; invisible to job code; the runner decrypts the one secret a job needs and removes the key from its environment. Creating secrets and connections needs the owner role.
- [x] **Loads**: deterministic Parquet extract (UTC, one thread, sorted) imported through the existing Parquet path into a new version with lineage and a profile job; an unchanged extract creates no version; one active load per source.
- [x] **Incremental** by watermark (`>=`, merge by key, newer row wins); **schema drift** (additive default, strict option; removed/retyped columns fail); unsupported column types skipped with a warning; **health** updated by every check and load.
- [x] **Sandbox**: connector jobs may also reach the source's port (from the stored connection, not the payload).
- [x] **Connections page** in the UI (secrets, connections with health and Check, dataset sources with Load now); accessibility scan covers it.
- [x] Loader insert switched from row-wise `executemany` (50k rows: 98 s) to column-wise `unnest` (1.6 s), measured locally.
- [ ] **Not in P8.4**: log-based change data capture, custom SQL sources, OAuth flows, TLS-verified connections against the test databases (the containers have no certificates; TLS verification is tested on the REST path with a generated CA), a Windows network sandbox.

### Commands executed and results

Windows 11, Docker Desktop.

| Command | Result |
|---|---|
| `uv run ruff check .`; `uv run ruff format --check .` | passed; 313 files formatted |
| `uv run mypy` | no issues in 182 source files |
| `uv run pytest` (SQLite, three parallel parts) | 89 passed, 11 skipped (services); 57 passed, 6 skipped; 450 passed |
| The same with `AXIOM_TEST_DATABASE_URL` + `AXIOM_TEST_S3_*` + `AXIOM_TEST_SERVICES=1` (Keycloak deselected) | 100 passed; 61 passed; 450 passed. The third part's session cleanup then hit the 120 s pytest timeout in `DROP DATABASE … WITH (FORCE)` while the other parts were still creating databases (local parallel split on one server); its leftover template database was dropped by hand |
| New tests | `tests/unit/test_connectors.py` 10; `test_connectors_rest.py` 5 (fake API, TLS with generated CA, process-isolated load); `test_connectors_sql.py` 11 on PostgreSQL 18.7 and SQL Server 2025 containers; owner-only connector routes and connector resources added to the server-mode sweeps |
| `pnpm check:types` / `lint` / `typecheck` / `test` / `build` | in sync; passed; passed; 30 passed; built |
| `AXIOM_E2E_PROD=1 playwright test p8-connections p7-accessibility` | 4 passed (it found and fixed one axe issue: a button label that did not contain its visible text) |
| `pnpm check:licenses`; `uv lock --check` | OK (python 79, npm 357); lock up to date |
| CI run 51803925199 (commit e5fd6b9) | **all 9 jobs passed**. Python on Linux: 595 passed, 18 skipped (the 11 database-connector tests need the services). Server storage on Linux (PostgreSQL + S3, sandbox required): 599 passed, 14 skipped. Server-mode services on Linux: 13 passed (all 11 connector tests against PostgreSQL 18.7 and SQL Server 2025 containers, plus Keycloak), 4 skipped (storage tests, run in the storage job); browser sign-in 2 passed. Python on Windows, Web + E2E on both systems, both release packages and supply chain also passed. |

The local E2E run against the Next dev server reloads pages in a loop on this computer (an existing spec failed the same way), so the production build was used, as CI does.

### Next task

P8.5: observability, signed artifacts, load tests and the deployment review.

## Session 14 — 2026-12-25 (P8.3: worker pools, project scope, job sandbox)

Decision record: [ADR-015](adr/ADR-015-worker-pools-job-sandbox.md). Threat model updated (P8.3 table; open item 2 now lists the remaining limits). No new dependencies: Landlock is called through `ctypes`.

- [x] **Worker pools**:
  - `projects.worker_pool` and `jobs.pool` (migration `0014_worker_pools`).
  - A runner with `AXIOM_WORKER_POOL` claims only its pool's jobs.
  - `axiom-admin set-pool` moves a project and its queued jobs, and writes an audit event. `axiom-admin pools` lists pools.
- [x] **Project scope for all job code**, inline and isolated (`axiom_api.persistence.scope`):
  - Every ORM read gets a project criterion. Writes into other projects, raw SQL and bulk inserts are refused. Users, members, audit and copilot tables are invisible.
  - The artifact store opens only the project's content (new index on `artifacts.locator`).
  - Every table must have a rule, checked by a test.
- [x] **OS sandbox of job processes** (`axiom_runner.sandbox`, `AXIOM_JOB_SANDBOX=auto|required|off`):
  - Linux Landlock covers files (runtime, the job's staging, the blob cache, the signing key), program start (none allowed), TCP (storage ports only, no listening) and signals.
  - On Windows, the Job Object allows a single process. Files and network are not restricted there, and the run record says so.
  - What was applied is recorded in each run's `resource_usage`.
- [x] **Fewer secrets in jobs**: job processes no longer load the service token. The OIDC secret and service token are removed from job settings, and `axiom-runner` drops unneeded secrets from its environment. Temporary files go to the job's staging directory.
- [x] **Linux enforcement verified in CI** (not locally). A local Linux run in Docker could not install dependencies: the container's network ran at about 33 KB/s. Landlock is available in Docker here (ABI 7). CI sets `AXIOM_TEST_REQUIRE_SANDBOX=1` on Linux so the sandbox tests fail rather than skip; result recorded below.
- [ ] **Not in P8.3**:
  - Per-pool database roles with row-level security, and per-pool bucket credentials. A compromised job can still use the shared credentials.
  - No file or network sandbox on Windows.
  - Landlock covers neither UDP nor `fork()`.
  - No API or UI for pools.

### Commands executed and results

Windows 11, Docker Desktop 29.9.2.

| Command | Result |
|---|---|
| `uv run ruff check .`; `uv run ruff format --check .` | passed; 299 files formatted |
| `uv run mypy` | no issues in 172 source files |
| `uv run pytest` (SQLite, three parallel parts) | 52 passed, 6 skipped (2 Keycloak, 4 server storage: these need the services); 89 passed; 440 passed |
| The same suite with `AXIOM_TEST_DATABASE_URL` + `AXIOM_TEST_S3_*` (PostgreSQL 18.7 + SeaweedFS 4.59) | 56 passed, 2 skipped (Keycloak); 89 passed; 440 passed. 0 test databases left |
| New tests (part of the above) | `test_project_scope.py` 3, `test_worker_pools.py` 6, `test_job_sandbox.py` 4 (Windows: process limit enforced, file access shown as not restricted, `required` refused), `tests/unit/test_sandbox_policy.py` 10 |
| `pnpm check:types` | in sync (no API schema change) |
| Browser E2E | not rerun locally (no web code changed); CI runs it on the push |
| CI run 51683955541 (commit cc2fb34) | 7 of 9 jobs passed. On both Linux Python jobs every sandbox test passed: the probe was refused files, programs and other ports; production jobs ran sandboxed on SQLite and on PostgreSQL + S3. Two older cancellation tests failed because their test handlers write a marker file outside the sandbox, which Landlock refused (578 and 582 passed). Fixed by running those two tests with `job_sandbox="off"`; no product change. |
| CI run 51685677215 (commit 936a5aa) | **all 9 jobs passed**. Python on Linux: 580 passed, 7 skipped. Server storage on Linux (PostgreSQL + S3): 584 passed, 3 skipped. In both, `test_job_sandbox.py` ran with `AXIOM_TEST_REQUIRE_SANDBOX=1`, and its only skip is the test meant for computers without Landlock. Python on Windows, Web + E2E on both systems, both release packages, server-mode services and supply chain also passed. |

### Next task

P8.4: read-only database and API connectors with SSRF protection and secret handling.

## Session 13 — 2026-12-24 (P8.2: PostgreSQL metadata, object storage, backups)

Decision record: [ADR-014](adr/ADR-014-server-storage-postgres-s3-backups.md). Threat model updated (P8.2 table; open item 1 now covers backup encryption). New dependencies: pg8000 (BSD-3-Clause) with scramp and asn1crypto; boto3/botocore/s3transfer (Apache-2.0) with jmespath. Test-only: `postgres:18.7` (PostgreSQL License) and `chrislusf/seaweedfs:4.59` (Apache-2.0) containers. MinIO was not used: its community edition was archived in 2026 and no longer publishes images.

- [x] **PostgreSQL metadata** via `AXIOM_DATABASE_URL`. Write transactions are serialised by one advisory lock, the same contract as SQLite `BEGIN IMMEDIATE`. TLS with verification is required for any host other than this computer. SQLite remains the default.
- [x] **Portable schema**:
  - The two circular foreign keys get their constraint after both tables exist on PostgreSQL. SQLite migrations are unchanged.
  - Migration `0013_job_queue_seq` replaces the queue's use of SQLite `rowid`.
- [x] **S3-compatible object storage** via `AXIOM_S3_*`.
  - Uploads are confirmed before the commit returns.
  - Downloads are checked against the sha256 address before entering the local cache.
  - Each upload carries a `ChecksumSHA256` that the server checks.
  - Optional server-side encryption must be confirmed.
  - Errors carry no secrets.
  - The orphan report reads the bucket.
- [x] **Backups**: one archive format for both setups.
  - Export from PostgreSQL is one REPEATABLE READ snapshot.
  - Restore needs an empty directory and an empty database, uploads blobs before metadata, and runs under the write lock.
  - The same path moves a local workspace onto server storage and back.
- [x] **Whole suite on server storage**: each test gets its own cloned database and key prefix (`tests/server_storage.py`), plus `tests/integration/test_server_storage.py` and `tests/unit/test_server_storage_config.py`. New CI job `server-storage` (Linux).
- [ ] **Not in P8.2**:
  - Backup archives are not encrypted by Axiom.
  - Server-side encryption has been checked against a stub, not a real encrypting provider. SeaweedFS's default setup refuses SSE requests.
  - PostgreSQL downgrade scripts are untested.
  - Sharing the model signing key between hosts is manual.
  - Worker isolation (P8.3).

### Defects found by the new tests and fixed

- Migrations 0002 and 0004 created a foreign key to a table that did not exist yet. SQLite accepts this; PostgreSQL refuses it.
- The job queue ordered by SQLite's hidden `rowid`, which PostgreSQL does not have.

### Commands executed and results

Windows 11, Docker Desktop 29.9.2, services from `deploy/test/compose.yaml` (PostgreSQL 18.7, SeaweedFS 4.59).

| Command | Result |
|---|---|
| `uv run ruff check .`; `uv run ruff format --check .` | passed; 289 files formatted |
| `uv run mypy` | no issues in 168 source files |
| `uv run pytest tests/integration` and `uv run pytest tests --ignore=tests/integration` (SQLite, in parallel) | 128 passed, 6 skipped (2 Keycloak, 4 server storage: these need the services); 430 passed |
| The same suite with `AXIOM_TEST_DATABASE_URL` + `AXIOM_TEST_S3_*` (PostgreSQL + S3, three parallel parts) | 45 passed; 87 passed, 2 skipped (Keycloak); 430 passed. Every per-test database was dropped afterwards (0 left) |
| `tests/integration/test_server_storage.py` (part of the 45) | 4 passed: workspace moved SQLite → PostgreSQL + S3 → SQLite with identical API results; two hosts sharing one database and bucket (cross-host job, 6-way name race: one 201, five 409); tampered object refused; wrong credentials stop start-up |
| `pnpm check:licenses`; `pnpm check:types` | permissive 426, noted 7, exception 1 (python 77, npm 357); in sync |
| Browser E2E | not rerun locally (no web code changed in this slice); CI runs it on the push |
| CI run 51659455211 (commit 6d8cdfe) | all 9 jobs passed, including the new `server-storage` job (whole Python suite on PostgreSQL + S3, Linux) and Web + E2E on Linux and Windows |

### Next task

P8.3: isolated worker pools and sandboxing for jobs of different projects.

## Session 12 — 2026-12-24 (P8.1: sign-in, project roles, audit log)

Decision record: [ADR-013](adr/ADR-013-server-mode-auth-rbac-audit.md). Threat model: [security/multi-user-threat-model.md](security/multi-user-threat-model.md). New dependencies: PyJWT (MIT), cryptography (Apache-2.0 OR BSD-3-Clause) with cffi and pycparser, httpx made explicit. Test-only: Keycloak 26.8.4 container (Apache-2.0).

- [x] **Server mode switch** `AXIOM_AUTH=oidc`, checked at start-up (public URL, issuer, client id, https unless loopback). Local mode unchanged (all earlier tests pass unmodified).
- [x] **OIDC sign-in**: code flow with PKCE S256, nonce, state bound to the browser, ID token checks (JWKS, asymmetric algorithms only, iss/aud/azp/exp/nonce), allowed domains, verified addresses only. Migration `0012_users_rbac`.
- [x] **Sessions**: hashed tokens, idle 60 min / max 12 h, sign-out, disabled users.
- [x] **Project roles** viewer/editor/owner; members by verified e-mail; last owner protected; deny-by-default route rules with a schema-wide test; 404 for non-members; project names unique per creator in server mode; copilot conversations private.
- [x] **Audit log** with SHA-256 hash chain; `axiom-admin audit-verify`; project audit page (owners) and admin endpoint.
- [x] **BFF**: public host check, the sign-in callback as the only cross-site GET, only Axiom cookies forwarded, Set-Cookie and same-site/issuer redirects passed back; OIDC client secret kept from the web process.
- [x] **UI**: sign-in page with reasons, redirect to sign-in on 401, account box with sign-out, read-only banner for viewers, Members & audit page.
- [x] **Real provider**: `deploy/test/compose.yaml` (Keycloak, test realm); `tests/integration/test_keycloak.py`; browser test `apps/web/e2e-server/sign-in.spec.ts`; CI job `server-services` (Linux).
- [ ] **Not in P8.1** (later slices or open items in the threat model): PostgreSQL/object storage, worker isolation between projects, rate limiting, provider single sign-out, user-management screen, deployment review, load tests.

### Defects found by the new tests and fixed

- The audit event for an allowed POST waited on the request's own database session, which still held SQLite's write lock after a handler read data back after committing ("database is locked"). The event is now handed to whichever finishes last: the middleware or the session teardown.
- Project names were unique across the whole deployment, so a name conflict revealed other people's project names. They are now unique per creator in server mode.

### Commands executed and results

Windows 11, Docker Desktop 29.9.2, Keycloak 26.8.4 from `deploy/test/compose.yaml`.

| Command | Result |
|---|---|
| `uv run ruff check .`; `uv run ruff format --check .` | passed; 283 files formatted |
| `uv run mypy` | no issues in 166 source files |
| `uv run pytest tests/integration` and `uv run pytest tests --ignore=tests/integration` (in parallel) | 128 passed, 2 skipped (the Keycloak tests, which need the services); 414 passed |
| `AXIOM_TEST_SERVICES=1 uv run pytest tests/integration/test_keycloak.py` | 2 passed (real Keycloak sign-in, roles, sign-out, wrong password, unverified address, code replay) |
| `tests/integration/test_server_mode.py` | 30 passed (part of the 128) |
| `pnpm check:types`, `lint`, `typecheck`, `test`, `check:licenses` | in sync; passed; passed; 30 passed (18 BFF policy, incl. 6 server mode); permissive 418, noted 7, exception 1 |
| `pnpm build` | passed |
| `AXIOM_E2E_PROD=1 pnpm test:e2e` (1 worker) | 19 passed (local mode unchanged) |
| `pnpm test:e2e:server` | 2 passed: browser sign-in at Keycloak through the BFF, cookie flags, viewer banner, members and audit page, sign-out, isolation; axe found no violations on the members and sign-in pages |
| CI run 51630675362 (commit ab88d0a) | all 8 jobs passed, including the new `server-services` job (Keycloak pytest + browser sign-in) on Linux |

### Next task

P8.2: PostgreSQL metadata (keeping SQLite for local mode), an S3-compatible object store adapter (MinIO in `deploy/test/compose.yaml`), encryption and backup/restore evidence for server mode.

## Session 11 — 2026-12-21 (P7.4: release, accessibility, performance, walkthroughs)

Decision record: [ADR-012](adr/ADR-012-release-packaging.md). User documents: [INSTALL.md](INSTALL.md), [WALKTHROUGHS.md](WALKTHROUGHS.md). New development dependency: `axe-core` (MPL-2.0, tests only).

- [x] **Release package.** `pnpm release` builds one zip: wheels, hash-locked requirements, built UI, launcher, documents, demo file, licences, and a manifest with the SHA-256 of every file. Nothing is published.
- [x] **Launcher.** `axiom.cmd` / `axiom.sh` install on first start, start all services, open the browser and stop cleanly. Data is kept outside the program folder.
- [x] **Installation, backup and restore documented and tested.** `scripts/release_smoke.py` runs them from the unpacked archive, in a folder whose name has spaces.
- [x] **Accessibility review.** See below.
- [x] **Performance review.** See below.
- [x] **Walkthroughs.** Four tours on synthetic data. `walkthroughs.spec.ts` performs them and checks numbers computed outside Axiom.
- [ ] **Native desktop build:** not done. It is optional in Build.md; reasons are in ADR-012.

### Release evidence

- Archive: 6.4 MB, 1,657 files. Smoke test passed on Windows: file hashes, first start (28 s, with Python packages already in uv's download cache), project, import, analysis, copilot off, backup, verify, restore, restart on the restored data (6.5 s) and clean stop.
- Reproducibility: two builds of the same source on one machine differ in five files: four with random keys that Next.js generates, plus the manifest that lists their hashes. All other files are identical, so **the archive is not byte-identical**; see ADR-012.

### Accessibility review (WCAG 2.2 A and AA, automated with axe-core 4.14.1, plus keyboard and zoom checks)

Every page is scanned in light and dark themes, first with only a dataset imported. The last page of every E2E flow is scanned again, when it shows real results. Problems found and fixed:

| Problem | Fix |
|---|---|
| Workflow steps could be connected only by dragging, and selected only by clicking | The inspector has a step list and an input menu for every port |
| Checkboxes and some text buttons were smaller than 24 px | Minimum target height set for the whole app |
| Scrolling tables and code blocks could not be reached with the keyboard | A shared scroll area that takes focus |
| At 200% zoom several pages scrolled sideways | The side bar becomes a top bar on narrow windows; tables scroll in their own area |
| Labels of connection points were ignored by screen readers | A valid role was added |

Not covered: no test with a real screen reader or with disabled users. The workflow canvas keeps its two-dimensional layout when zoomed. Automated scans find only part of all accessibility problems.

### Performance review (i7-10510U 4C/8T, 15.8 GiB, Windows 11, Python 3.11.17, Node 24.20.0, Chromium 159)

- **Pages** (`scripts/benchmark_ui.mjs`; production build, 100,000-row dataset, 3 loads each, empty cache): median 0.24 to 0.62 s until the page is idle, with 152 to 371 KiB of JavaScript. The dataset profile is the slowest page. One of three loads of the Models page took 2.8 s; the cause was not found.
- **Engine:** no regression. Import and exact profile take 0.81 s for 100,000 rows and 3.45 s for 1,000,000. All 12 statistics scenarios are within 10% of the P3 figures, or faster.
- **Import to finished profile, through the API and runner:** 6.1 s for 100,000 rows and 9.5 s for 1,000,000. The P1 figures (1.5 s and 4.4 s) predate the separate process that now runs each job. Starting it costs 2 to 3 s per job. Job processes no longer load the web framework or migration tool, which cut the 100,000-row time from 7.0 to 6.1 s (one run each).
- The P4 model-training benchmarks were not repeated; that code has not changed.

### Defects found and fixed during P7.4

- Job processes imported FastAPI and Alembic without using them (above). A test now prevents this.
- The first walkthrough imported money as a float, so a total showed as 172310.44999999995. The product was right to show it; the guide now uses the decimal type.

### Commands executed (final P7.4 run)

| Command | Result |
|---|---|
| `uv run ruff check .` / `ruff format --check .` / `mypy` (strict, 159 files) | pass |
| `uv run pytest` (run as two parallel halves) | **512 passed** (98 + 414) |
| `pnpm check:types` / `lint` / `typecheck` / `test` / `build` | in sync / pass / pass / 24 passed / pass |
| `pnpm test:e2e` (production build) | **19 passed** (adds accessibility and walkthroughs) |
| `pnpm check:licenses` | OK |

CI for P7.3 (`bddb89d`, run 50759912401): all 5 jobs passed. CI for P7.4 (`ace5c23`, run 50769576852): all 7 jobs passed, including the release package on Linux and Windows.

### P7 gate (Build.md)

| Criterion | Evidence |
|---|---|
| Re-import a portable workflow into a clean workspace | P7.1 entry |
| Exported Python and notebook run, and outputs match | P7.1 entry |
| Supported SQL matches the engine; unsupported nodes are flagged | P7.1 entry |
| Schedule restart and idempotency | P7.2 entry |
| Reports trace each claim to artifact and method | P7.2 entry |
| AI cannot fabricate metrics, bypass permissions or expose secrets; works without a provider | P7.3 entry |

### Known limitations (P7.4)

- The archive is not signed. Linux is tested in CI only, and macOS is not tested.
- The first start needs the internet, and uv and Node.js must be installed.

## Session 10 — 2026-12-21 (P7.3: optional AI copilot)

Decision record: [ADR-011](adr/ADR-011-ai-copilot.md). Methods and limits: [docs/methods/copilot.md](methods/copilot.md). The owner chose the Anthropic adapter. New dependency: `anthropic` (Apache-2.0), imported only when the copilot is on.

- [x] **Provider adapter and stub.** Neutral interface; Anthropic through the official SDK; a deterministic stub for tests. Off by default.
- [x] **Typed tools.** Fourteen tools, schema-validated and limited to one project: inspect metadata and methods, validate and propose a workflow, request a run, read stored results, request sample rows.
- [x] **Approvals.** Changes, runs, result values and raw rows wait for the user, who sees the exact arguments or data. Each request can be decided once.
- [x] **Number provenance.** Values are inserted from checksummed artifacts. Numbers that Axiom did not supply are withheld.
- [x] **Consent, budgets and transparency.** Agreement is tied to provider, model and destination; token, cost and step limits; a view of everything sent.
- [x] **Interfaces.** Migration `0011_copilot`; API `/copilot/*`; **Copilot** page.

### P7.3 gate evidence (Build.md P7: AI)

| Gate criterion | Evidence |
|---|---|
| AI cannot fabricate metrics | A scripted model invents a mean and a p-value, and cites references it was never given: all withheld. The one cited value equals the value at its pointer in the stored artifact. |
| AI cannot bypass permissions | Runs and workflows do not exist until approved, and run once. Unknown tools, other projects' ids, bad arguments, injected dataset names and claimed approvals have no effect. |
| AI cannot expose secret data | Cell values are absent from everything sent until a row request is approved. The provider key and service token are absent from requests, API output and logs. No tool reads files or settings. |
| Provider disabled / no-key path works | Off by default, and the API and runner do not import the SDK. Missing credentials give a clear message. The rest of the test suite runs with no provider. |

### Commands executed (final P7.3 run)

| Command | Result |
|---|---|
| `uv run ruff check .` / `ruff format --check .` / `mypy` (strict, 159 files) | pass |
| `uv run pytest` | **511 passed** |
| `pnpm check:types` / `lint` / `typecheck` / `test` / `build` | in sync / pass / pass / 24 passed / pass |
| `pnpm test:e2e` | **15 passed** (adds `p7-copilot`) |
| `pnpm check:licenses` | OK |

### Known limitations (P7.3)

- **No real model has been called.** The Anthropic adapter is tested only against an offline transport, so live behaviour and answer quality are unverified.
- The number check is lexical: it does not judge the sentence around a number, and a small whole number can match an unrelated one.
- Answers arrive whole, not streamed. Conversations cannot be deleted in the app yet.

## Session 9 (continued) — 2026-12-18 (P7.2: reports and scheduling)

Methods: [docs/methods/reports-and-scheduling.md](methods/reports-and-scheduling.md). New dependency: `tzdata` (Apache-2.0) for platform-independent time-zone data.

- [x] **Reports from real artifacts.**
  - Definitions combine author text with stored statistical results, model versions, decision runs and workflow node outputs.
  - Rendering quotes values only; nothing is recomputed, and no LLM is involved.
  - Every value, table cell and chart bar is a claim with an evidence entry (artifact id, sha256, method, source, dataset versions, run id) and a pointer into the stored artifact.
  - Renders are immutable (JSON, HTML, CSV plus a content hash). Verify re-opens the evidence and compares every claim.
- [x] **Scheduling.**
  - Hourly, daily, weekly and monthly triggers in an IANA zone, with explicit DST rules: gap times shift forward once, repeated times run once.
  - The occurrence key is the local wall time, with a unique row written before any job is queued.
  - `checked_until` and `next_run_at` are persisted; overlap is skipped; the missed-run policy is `skip` (default, recorded) or `run_latest`.
  - Targets are a pinned workflow revision or a report render.
  - The scheduler is a thread in the runner: **schedules run only while the runner is running**. This is stated in the API (`note`), on the page and in the README.
- [x] **Interfaces.**
  - Migration `0010_reports_schedules` (backups count the new tables).
  - API: `/projects/{id}/reports`, `/reports/{id}/renders`, `/report-renders/{id}/export|verify`, `/projects/{id}/report-sources`, `/projects/{id}/schedules`, `/schedules/{id}/enabled`, `/schedule-previews`, `/timezones`.
  - Runner job `report.render`.
  - Pages: **Reports** (section builder, render, downloads, Verify) and **Schedules** (target, trigger, zone, preview of the next 5 local times, history, pause/resume).

### P7.2 gate evidence (Build.md P7: scheduling and reports)

| Gate criterion | Evidence |
|---|---|
| Schedule restart and idempotency tested | `test_scheduler.py`: repeating a tick or rewinding the checkpoint starts nothing new. Two concurrent tickers start each occurrence once. A new application state on the same workspace keeps `next_run_at` and the history. A three-day stop is recorded as `skipped_missed`, and the following slot runs. |
| Time zone / DST, no overlap, missed-run policy | London daily across both 2026 DST changes (09:00Z, then 08:00Z); gap and repeated times; hourly keys unique through DST. A still-running previous job gives `skipped_overlap`; `run_latest` runs only the latest missed time. |
| Reports trace each claim to an artifact and method | `test_api_reports.py`: every claim, table cell and chart bar resolves to an artifact whose sha256 and method are recorded, and the value equals the stored one. An altered claim fails verification. Renders survive definition edits. Browser test renders and verifies a report built from a decision run. |

### Commands executed (final P7.2 run)

| Command | Result |
|---|---|
| `uv run ruff check .` / `ruff format --check .` / `mypy` (strict, 152 files) | pass |
| `uv run pytest` | **472 passed** |
| `pnpm check:types` / `lint` / `typecheck` / `test` / `build` | in sync / pass / pass / 24 passed / pass |
| `pnpm test:e2e` | **14 passed** (adds `p7-reports-schedules`) |
| `pnpm check:licenses` | OK (adds `tzdata`, Apache-2.0) |
| CI run 50297900372 (`4721ea5`) | **all 5 jobs passed** |

Screenshot review: "1 renders" and "1 artifacts" plurals fixed; the summary field now clears after a report is created; the "Time" label was ambiguous with "Time zone" and is now "Time of day".

### Known limitations (P7.2)

- No email or other delivery, no PDF export, no cron expressions; monthly days are limited to 1–28.
- The scheduler does not run while the runner is stopped (no OS service). Missed times are recorded and handled by policy.

## Session 9 — 2026-12-18 (P7.1: workflow compiler and export)

The owner approved P6 and asked to proceed to P7, which ships as P7.1 to P7.4 in order. Methods: [docs/methods/workflow-export.md](methods/workflow-export.md).

- [x] **P7.1 Export bundle** from the portable manifest.
  - Contents: `run.py` (standalone entry script on the pinned engine SDK), `workflow.ipynb` (one cell per node, in execution order), DuckDB SQL for the relational subset, `capabilities.json` (per-node support, blockers, limitations), `requirements.txt` (exact dependency pins), README with setup and run commands.
  - Deterministic; no data unless opted in; user text never becomes code.
- [x] **`axiom_engine.sdk.Workflow`**: binds digest-checked inputs and runs nodes through the app's planner and executor, with caching.
- [x] **Import:** `POST /projects/{id}/workflow-imports` remaps a manifest's inputs to dataset versions here (sha256 must match; a mismatch needs a flag and an identical schema, and is recorded).
- [x] **Interfaces:** `POST /workflow-revisions/{id}/exports`; CLI `axiom export` (alongside `validate`, `run`, `export-sql`); **Export code** button in the workflow editor (browser test downloads the bundle).
- [x] A test fails when two API models share a class name (this happened twice; previously only the TypeScript build caught it).

### P7.1 gate evidence (Build.md P7, compiler part)

| Gate criterion | Evidence |
|---|---|
| Re-import a portable workflow into a clean workspace with approved fixtures | A second workspace re-imports the same CSVs (identical normalized sha256); the imported revision's output has the same sha256 as the original run. |
| Run the exported Python and notebook in the locked environment; compare outputs | `run.py` and the notebook's code cells run as fresh processes; relational outputs are identical row for row, and the statistical result tables are identical. |
| Supported SQL matches the engine; unsupported nodes flagged | Exported SQL returns the engine's rows; the summary node is flagged as unsupported in `capabilities.json` and the README. |

The notebook is checked by running its code cells in order in a fresh Python process, not through a Jupyter kernel (Jupyter is not a dependency, and Axiom never executes notebooks).

## Session 8 — 2026-12-18 (P6: prescriptive analytics, scenarios, decision briefs)

The owner approved P5 and asked to proceed to P6. Decision record: [ADR-010](adr/ADR-010-prescriptive-analytics.md). Methods and validation: [docs/methods/prescriptive.md](methods/prescriptive.md). No new dependencies: HiGHS ships with SciPy 1.17.1.

- [x] **P6.1 Models and solving.**
  - Explicit LP/MILP models (variables, objective and constraints with units, assumptions, evidence references checked against the project).
  - Templates: resource allocation, transportation, shift scheduling.
  - HiGHS via SciPy with mapped statuses (optimal / feasible with bound and gap / time_limit / infeasible / unbounded / error).
  - An independent feasibility check gates every recommendation.
  - Shadow prices and reduced costs (LP), constraint residuals and binding flags.
- [x] **P6.2 Scenarios and uncertainty.**
  - Immutable model revisions (hash; stale saves refused).
  - Sweeps and named scenarios, each solved through the solver.
  - Monte Carlo with explicit distributions, Gaussian-copula correlation and recorded seed; evaluate and reoptimize modes; violation probabilities with Wilson intervals; rank-correlation sensitivity.
  - Runs execute in the job runner on a pinned revision.
- [x] **P6.3 Decision brief.** Problem, objective, constraints, assumptions, checked recommendation, alternatives, uncertainty, risks, evidence; content hashed; one-way approval by a named person; supersession. HTML and JSON export with provenance. Nothing is executed.
- [x] **Interfaces.** Migration `0009_decisions` (backups count the new tables); API `/decision-models`, `/decision-runs`, `/decision-briefs`, `/decision-templates`; CLI `axiom optimize`; **Decision Lab** page (template form with preview, editable limits saved as revisions, four run types, results, history, briefs).

### P6 gate evidence (Build.md P6)

| Gate criterion | Evidence |
|---|---|
| Known small LP and integer allocation optima verified independently | Wyndor LP: value 36 at (2, 6), shadow prices (0, 1.5, 1), with a duality certificate (also for 20 random LPs). Knapsack, transportation and scheduling optima equal brute-force enumeration. |
| Infeasible / unbounded / time-limit handled | LP and MILP infeasible and unbounded, including HiGHS's ambiguous status. A market-split MILP times out with no incumbent (no decision shown). A limit with an incumbent reports bound and gap. |
| Constraints checked numerically | Every result carries its maximum scaled violation; a vector that fails the check is rejected even if the solver calls it optimal. |
| Reproducible Monte Carlo seed and analytic mean/variance fixture | Same seed gives identical results; the mean is within 4 MC SEs and the variance within 2 % of analytic values, with and without correlation; the violation probability matches Φ inside its Wilson interval; the API repeats a run bit for bit. |
| Changing budget affects result through solver, not the UI | Engine sweep (0, 15, 30, 50, 50); API revision 2 (budget 40) gives 50 while revision 1 still gives 30; browser test: editing the limit to 40 and re-running gives 55. The UI only edits the stored model. |
| Export scenario and decision report with provenance | Run CSV/JSON from the stored envelope; brief HTML includes model revision and hash, run id, solver, environment hash, approver and content hash (API test and browser test). |

Defects found and fixed:
- **Binary bound normalisation:** binary variables were forced to [0, 1], silently undoing an "unavailable" pair fixed at 0 in scheduling. Found by the scheduling test; bounds are now narrowed to [0, 1] instead.
- **Rank correlations:** reporting achieved rank correlations crashed for two inputs, because SciPy returns a scalar rather than a matrix. Found by the analytic Monte Carlo test; Spearman is now computed directly from ranks.
- **Screenshot review (UI):** negative zeros ("-0") in decisions, reduced costs and shadow prices; table columns running together; a lower interval bound of 1e-19 instead of exactly 0 when no violations occurred; "1 constraints".
- **Tests wrong, engine right:** two expectations were mine, not engine bugs. A 0/1 knapsack optimum (36, confirmed by brute force) and the shadow price of a budget when ads are already at their maximum (1.25, not 1.5).

### Commands executed (final P6 run) and CI

| Command | Result |
|---|---|
| `uv run ruff check .` / `ruff format --check .` / `mypy` (strict, 142 files) | pass |
| `uv run pytest` | **454 passed** (P6 adds 25) |
| `pnpm check:types` / `lint` / `typecheck` / `test` / `build` | in sync / pass / pass / 24 passed / pass |
| `pnpm test:e2e` | **13 passed** (adds `p6-decisions`) |
| `pnpm check:licenses` | OK |
| CI run 50289820345 (`4504a0e`) | **all 5 jobs passed** |

### Known limitations (P6)

- Linear and integer-linear models only (no quadratic, nonlinear or stochastic programming).
- The Decision Lab page edits limits and runs single-input uncertainty analyses; several inputs, correlations, coefficient edits and manual models are available through the API and CLI.
- Duals are not reported for integer programs (use sweeps).
- Decision models are not workflow nodes yet (P7 compiler).

## Session 7 — 2026-12-14 (P5C: qualitative workspace)

- [x] **P5C** ([docs/methods/qualitative.md](methods/qualitative.md)).
  - Immutable, versioned documents from text or from an imported dataset (respondent id plus attributes).
  - Hierarchical codebook; every save is a full revision; codes are retired, never deleted.
  - Exact evidence spans (code points, quote copy, quote hash), checked on creation and again on export.
  - Opt-in local keyword suggestions with human approval; memos; co-occurrence; comparison by attribute; exports; mixed-methods join to a new dataset version.
  - Migration `0008_qualitative`; backups count the new tables. No new dependencies.
  - **Qualitative** page: documents and coding, codebook, analysis.

### P5C gate evidence (Build.md P5, qualitative part)

| Gate criterion | Evidence |
|---|---|
| Code spans resolve to exact original immutable text | CRLF, emoji and combining-accent text survives storage byte for byte; wrong offsets are refused; evidence stays on its document version; tampered evidence stops the export (`test_spans_resolve_to_exact_immutable_text`) |
| Codebook revisions preserve history | `test_codebook_revisions_preserve_history` |
| Exports match annotations | `test_exports_match_annotations` (field by field) |
| Suggestions never appear as approved codes | Not in analysis, matrix or approved export until a person approves; machine origin stays visible (`test_suggestions_need_consent_and_never_count_until_approved`, E2E) |
| Mixed-method join checked | Hand-checked output rows; misses on both sides reported; duplicate keys refused (`test_csv_transcripts_crosstab_and_mixed_join`, `tests/qualitative/test_mixed.py`) |

Defects found and fixed:
- **Line endings:** reading stored text in text mode would have turned CRLF into LF and shifted every later offset. Found in review before the first run; bytes are now decoded directly, and the gate test uses CRLF text.
- **The joined dataset leaked DuckDB's `file_row_number` column.** The engine test selected named columns and missed it; the API test caught it. The engine test now checks the full column list.
- **The joined dataset had no profile,** so its page was empty. Found by the browser test; the join now queues a profile job like other imports.
- **A schema name clash** (`RevisionOut`) broke the generated workflow type. Found by the type check; renamed.

### Commands executed (final P5 run) and CI

| Command | Result |
|---|---|
| `uv run ruff check .` / `ruff format --check .` / `mypy` (strict, 133 files) | pass |
| `uv run pytest` | **429 passed** |
| `pnpm check:types` / `lint` / `typecheck` / `test` / `build` | in sync / pass / pass / 24 passed / pass |
| `pnpm test:e2e` | **12 passed** (adds `p5a-causal`, `p5b-mechanistic`, `p5c-qualitative`) |
| `pnpm check:licenses` | OK |
| CI | P5A `873c1b6`, P5B `b580b7a`, P5C `2b0b9bd` (run 49821763536): **all 5 jobs passed** each time. The P5C push was delayed two days because GitHub was unreachable from this machine; it went through unchanged. |

### Known limitations (P5)

- Causal: back-door adjustment and two-group difference-in-differences only. No front-door, instrumental variables or staggered adoption.
- Mechanistic: two templates; no general model language yet.
- Qualitative: no PDF/DOCX extraction, topic models or coder-agreement statistics. The attribute list on the Analysis tab comes from the documents on the current list page (50 per page).
- The qualitative tables are not workflow nodes.

## Session 6 (cont.) — P5B: mechanistic lab

- [x] **P5B** ([docs/methods/mechanistic.md](methods/mechanistic.md)).
  - Curated templates `first_order_decay` and `inventory_stock_flow`: equations as reviewed code, never evaluated from input.
  - Explicit time and state units; parameter units checked by dimension and converted (`unit_error`); hard and search bounds (`parameter_out_of_bounds`); column unit checks (`unit_mismatch`).
  - SciPy `solve_ivp` with the method and tolerances you choose.
  - Data-free simulation (`POST /mechanistic/simulate`) with the analytic comparison.
  - Calibration `mech.fit` (registry method): bounded least squares, time-ordered holdout against persistence, Jacobian-based SE/CI with identifiability, bound and residual checks, local and ±10 % sensitivity.
  - Fixed parameters are labelled structural and fitted ones empirical.
  - **Mechanistic** page: equations and assumptions shown, unit-aware parameter table, simulate/calibrate tabs, trajectory charts.
- Gate evidence (Build.md P5, mechanistic part):
  - **Analytic first-order solution matches numerical simulation:** agreement to 1e-7 for 4 solvers at rtol 1e-10, plus an in-result solver-accuracy check.
  - **Unit and bound errors rejected:** 7 refusal cases (engine and API 422).
  - **Additionally:** known parameters are recovered inside their 95 % CIs for both templates; misspecification is flagged.
  - **Browser test (`p5b-mechanistic.spec.ts`):** simulate → unit error refused → calibrate with holdout (k̂ within 0.02 of 0.15).
- Defects found and fixed:
  - **The finite-difference Jacobian was below the solver error level,** so the inventory fit never left its starting values. The step is now tied to the solver rtol.
  - **The first browser calibration estimated k ≈ 0.10/0.20.** The test fixed X∞ = 0 while the data decay to 10: correct behaviour for a misspecified structure. The test now fits X∞.
  - **Observation points were hidden under the model line** in the trajectory chart.
  - **The P3 test `test_long_bootstrap_is_cancelled_by_force` became timing-dependent.** It slept a fixed 4 s before cancelling, but job start-up could take longer as the registry imported every method module (now including causal and mechanistic). The cancel then landed before the computation, so the job stopped cooperatively instead of being terminated. Two fixes: the registry is lazy (`get_method` imports only the module it needs), and the test cancels after a marker written when SciPy's bootstrap actually starts (test-only handler module). Its assertions are unchanged. One later full run also had a single unnamed failure before the marker was added; the next full run passed 424/424.

## Session 6 — 2026-12-08 (P5A: causal analysis)

The owner approved P4 and asked to proceed to P5. Build.md splits P5 into separately shippable P5A, P5B and P5C.

**Owner decision (2026-12-08):** current DoWhy (0.13/0.14) pins `scipy<=1.15.3` on Python 3.11, which would downgrade the validated P3 SciPy 1.17.1, and adds about 30 heavy dependencies. Asked to choose, the owner selected: identification in Axiom on networkx d-separation, with no DoWhy. Recorded in [ADR-009](adr/ADR-009-causal-analysis.md); the Build.md text is unchanged.

- [x] **P5A causal workspace** ([docs/methods/causal.md](methods/causal.md)).
  - Graph: a user-authored DAG with latent nodes. Cycles and unknown or missing nodes are refused.
  - Every causal assumption must be confirmed explicitly (otherwise 422 before queueing).
  - Back-door identification uses networkx (BSD-3) `is_d_separator` / `find_minimal_d_separator`.
  - `not_identified` means no estimate is produced. A new optional `StatisticalResult.semantic_status` carries this status.
  - A user-chosen adjustment set is validated (mediator, collider and latent sets are refused, naming the open path).
  - ATE estimators: regression with interactions (g-computation, HC3) and IPW (Hájek weights, seeded bootstrap, optional trimming with the estimand relabelled).
  - Diagnostics: overlap, balance (SMD, balance chart).
  - Refutations: placebo, random common cause, subsets — labelled robustness checks.
  - Difference-in-differences: explicit groups and periods; cluster-robust SE; differential pre-trend diagnostic worded as non-confirmatory; means-by-period chart.
  - Registered as `causal.ate` / `causal.did`, so the API, CLI, workflow nodes and exports all apply.
  - **Causal** page: form-based graph editor with an SVG drawing and text alternative, assumption checklist, configuration review, history.

### P5A gate evidence (Build.md P5, causal part)

| Gate criterion | Evidence |
|---|---|
| Simulated confounded data with known ground truth: estimate within a predeclared tolerance; assumptions reported | Tolerance declared in the test module: \|error\| < 0.15 and the 95 % CI contains the truth. True ATE 2: regression and IPW pass, while the naive difference is biased by more than 0.8. Heterogeneous and mediated effects also pass. The envelope lists the confirmed assumptions, limitations, identification table and checks (`test_confounded_effect_recovered_within_tolerance` and others). |
| Non-identifiable graph yields no effect estimate | Latent confounder: status `not_identified`, ATE null with the reason, the unblockable path `treated ← U → y`, no tests, `n_used` = 0 (engine test and E2E) |
| Randomised fixture and DiD known effect | Randomised: empty adjustment set, recovers 1. DiD: recovers 3 (\|error\| < 0.2, CI covers), and δ equals the 2×2 difference of means. Differential pre-trends are flagged. |
| No naive conditioning on mediators or colliders; DAG user-reviewed | Mediator and M-bias collider adjustments are refused with explanations. Identification never adjusts for descendants of the treatment. The graph is only what the user authored. |

Defects found during P5A and fixed:
- **Boolean treatment columns:** the importer types `yes`/`no` columns as boolean, so the first browser run correctly failed with `treatment_not_binary`. The page now pre-fills `true`/`false` for boolean treatments and shows the column type.
- **UI issues found in screenshots:**
  - DAG nodes were invisible (wrong CSS variable names);
  - arrows that skip a layer were hidden behind nodes (now arcs);
  - small graphs scaled up too large;
  - an empty Charts panel (balance and DiD charts added; ECharts `MarkLineComponent` registered);
  - p-value underflow was shown as `0.00e+0`;
  - causal history did not refresh after a run.

## Session 5 — 2026-12-02 (P4: predictive analytics and model lifecycle)

The owner approved P3 and asked to proceed to P4. Architecture and trust model: [ADR-008](adr/ADR-008-predictive-analytics.md). Methods and validation: [docs/methods/predictive.md](methods/predictive.md).

### P4 items

- [x] **P4.0 Dependency and infrastructure.**
  - scikit-learn 1.9.1 (BSD-3-Clause; with joblib, threadpoolctl and cloudpickle, all BSD-3-Clause) in a new engine extra `ml`; lockfile updated; license policy check passes.
  - Migration `0007_models` adds `model_versions` and `model_predictions`; backups count both.
  - Trusted model bundles: HMAC-SHA256 under a per-workspace key; digest and HMAC verified before unpickling; exact environment match required.
  - No model import endpoint; raw model download returns 403. Threat model updated.
- [x] **P4.1 Guided training** (shared `run_training`: runner job `model.train` and CLI `axiom train`).
  - Regression: baseline, OLS, ridge, gradient boosting (default tree model), random forest. Classification: baseline, logistic, gradient boosting, random forest. Clustering: k-means.
  - Typed features: auto, numeric or categorical. Dates are refused as features.
  - Target-free screening for identifiers and constant columns (excluded, with an override).
  - Target-leakage screen on training rows only (flagged, sets `assumption_warning`).
  - Splits: random, stratified, group, time; each verified, with the verification reported as checks.
  - Preprocessing lives inside the Pipeline, so it is fitted on training folds only.
  - Optional small-grid tuning on training CV; selection by training CV, never by test.
  - The manifest records seed, folds (sizes and validation-row digests), train/test row digests and class counts.
- [x] **P4.2 Metrics and lifecycle.**
  - Metrics: MAE, RMSE, R²; accuracy, balanced accuracy, precision, recall, F1, ROC-AUC, log loss. Undefined values are null with a reason.
  - Seeded bootstrap intervals over test rows.
  - Classification outputs: confusion matrix, class balance, ROC curve, threshold table.
  - Clustering: silhouette, with caveats.
  - Explainability: permutation importance on held-out rows; validated coefficients (non-identifiable designs reported as such).
  - Model card, Markdown and HTML exports, environment record.
  - Inference validates the feature schema (missing features and type changes refused; unknown categories and missing values counted). The output is a new immutable dataset version with typed pass-through columns.
- [x] **P4.3 Forecasting.**
  - Frequency inferred or declared; gap and duplicate refusals; explicit zero-fill only for sums.
  - Models: naive and seasonal naive (baselines), ETS, ARIMA.
  - Rolling-origin backtest with MAE/RMSE per step and empirical interval coverage.
  - Interval methodology documented per model.
  - Outputs labelled history, fitted (in-sample), backtest (held-out) and forecast.
- [x] **UI: Models page** (navigation: "Models").
  - Explicit configuration form, then an exact JSON review before training.
  - Registry and result view: candidates with CV and held-out metrics, baseline comparison, charts, checks, manifest, limitations, exports.
  - Scoring panel and forecast chart.
  - Reviewed in screenshots of the regression and forecast views.

### P4 gate evidence (Build.md P4)

| Gate criterion | Evidence |
|---|---|
| Synthetic regression/classification and seasonal series give reproducible held-out metrics, baseline comparisons and prediction artifacts | **Same seed:** identical split and metrics; a different seed changes the recorded split (`test_regression_held_out_metrics_are_reproducible_and_independently_correct`). **Independent recomputation** from the stored predictions (1e-12): MAE, RMSE, R²; accuracy, precision, recall, F1, ROC-AUC. **Baselines:** always evaluated; the selected model beats them on the synthetic data. **Forecast:** seasonal naive and ETS beat naive; ETS/ARIMA backtests equal direct statsmodels fits (1e-10). **Prediction artifacts:** test predictions Parquet per model version; scoring creates new dataset versions (API test, E2E). |
| Automated leakage check: preprocessing fitted only on training | `test_preprocessing_is_fitted_on_training_rows_only`: with a time split and a level shift in the test period, the fitted imputer median and scaler mean equal training-row statistics (1e-12) and differ from all-row statistics. The target-leakage screen flags a near-copy of the target (`test_target_leakage_is_flagged_on_training_rows`). |
| Grouped/time split correctness | **Group:** no group on both sides, checked independently, and 0 shared inside CV folds. **Time:** max(train date) < min(test date) and whole days only, with 5 rows per date (`test_time_split_never_straddles_equal_timestamps`). **CV folds** are recorded and disjoint (`test_split_manifest_records_disjoint_cv_folds`). **Forecast backtest uses only the past:** changing values after the last origin leaves that origin's forecasts bitwise identical for all four models. |
| Model reload in the same locked environment reproduces predictions | Bitwise-equal predictions after sign → load: linear, random forest, gradient boosting, logistic probabilities, ETS, ARIMA, seasonal naive (`test_bundle_predict.py`). Tampered file, foreign key and environment mismatch are refused. A tampered tag through the API fails with `model_signature_invalid`. |
| Invalid target / no classes, unknown categories, missing features handled | Each refusal has a code and a test: `invalid_target` (string regression target, float classification target), `insufficient_classes`, `class_too_small`, `positive_class_required`, `missing_features` (engine and API 422), `feature_type_mismatch`. Unknown categories are counted per feature (engine, API, E2E: "region: 1"). |
| Interface parity | API runner envelope = CLI `axiom train` envelope for the same snapshot and configuration (`test_api_and_cli_training_results_are_identical`). |
| Execution contract | A long grid search in a spawned job process is force-cancelled; nothing is registered and staging is cleaned (`test_ml_resources.py`). |

### Benchmarks (`uv run python scripts/benchmark_ml.py`; i7-10510U 4C/8T, Windows 11, Python 3.11.17; synthetic seeded data; fresh process per scenario, 4 threads; times include cold imports, screening, CV, held-out evaluation and importance)

| Scenario | Rows | Seconds | Peak RSS | Selected (held-out primary) |
|---|---|---|---|---|
| regression, 10 numeric + 1 categorical: baseline, linear, gradient boosting (defaults) | 100,000 | 20.6 | 256 MiB | linear (RMSE 0.288) |
| regression: baseline, linear | 1,000,000 | 25.9 | 710 MiB | linear (RMSE 0.288) |
| regression: baseline, gradient boosting | 1,000,000 | 74.5 | 710 MiB | gradient boosting (RMSE 0.614) |
| regression: baseline, linear, random forest (opt-in) | 100,000 | 131.6 | 456 MiB | linear |
| classification: baseline, logistic, gradient boosting, stratified | 200,000 | 56.1 | 315 MiB | logistic (AUC 0.997) |
| classification: baseline, logistic, random forest (opt-in) | 200,000 | 161.7 | 458 MiB | logistic |
| classification: logistic with grid tuning | 50,000 | 16.7 | 213 MiB | logistic (AUC 0.997) |
| clustering k = 2..8, 5 features | 100,000 | 11.0 | 452 MiB | k = 3 (silhouette 0.80) |
| forecast, daily 3 years, naive/seasonal naive/ETS/ARIMA, 5 origins × 28 | 1,095 | 5.2 | 184 MiB | ETS (MAE 0.22) |

### Defects found and fixed during P4

- **Random-forest predictions differed in the last bits between calls.** Parallel prediction sums tree outputs in thread-completion order. Found by the reload test; prediction is now single-threaded (training stays parallel and seeded).
- **The first benchmark found the random forest impractical:** 407 s and 2.6 GB for a 100k-row regression (200 fully grown trees × 6 fits, plus 101 single-threaded importance predictions over 20k rows). Fixes:
  - histogram gradient boosting is now the default tree model (20.6 s for the same scenario);
  - the forest uses 100 trees with at least 5 rows per leaf (131.6 s, 456 MiB);
  - permutation importance uses at most 5,000 seeded test rows.
- **statsmodels ETS failed on plain NumPy input** with pandas 3. Inputs are now indexed Series.
- **ARIMA fitted values were a read-only array.** They are now copied before editing.
- **DuckDB 2.0 needs results consumed before the next statement.** Fixed in prediction writing.
- **Classification bootstrap took ~10 s per model** (scikit-learn metric calls ×1,000). Replaced by a vectorised path, tested equal to scikit-learn.
- **Clustering silhouette peaked at 1.7 GB** on 100k rows (10k-row sample, 1 GB distance chunks). The sample is now 5,000 rows with 128 MiB chunks: 452 MiB and 11 s.
- **UI issues found by screenshots and E2E, now fixed:**
  - an error banner showed when there was no error;
  - the status badge was duplicated;
  - chart axis titles were misplaced;
  - the forecast view footnote described test-row bootstrap intervals, which don't apply to forecasts;
  - export links used the wrong path (`/api/v1` instead of the `/api/axiom` proxy).

### Commands executed (final run) and CI

| Command | Result |
|---|---|
| `uv run ruff check .` / `ruff format --check .` / `mypy` (strict, 121 files) | pass / 197 files formatted / no issues |
| `uv run pytest` | **378 passed** (P4 adds 37 in `tests/ml`, 4 API and 1 process-isolation integration tests) |
| `pnpm check:types` / `lint` / `typecheck` / `test` / `build` | in sync / pass / pass / 21 passed / pass |
| `pnpm test:e2e` | **9 passed** (new `p4-models.spec.ts`: configure → review → train → held-out evaluation → model card → score) |
| `pnpm check:licenses` | OK (python 57, npm 357) |
| CI run 46906645751 (`f62487d`) | **all 5 jobs passed**: Python ubuntu + windows, Web + E2E ubuntu + windows, dependency vulnerabilities + licenses |

### Known limitations (P4)

- The random forest is slow beyond ~100k rows (opt-in; documented).
- Workflow nodes for training and scoring are planned with the P7 compiler.
- Not built: calibration curves, SHAP, multi-series forecasting, exogenous regressors, holiday effects, portable model export or sharing between workspaces, nested CV, end-to-end UI timing benchmarks.
- Restored backups do not include the signing key, so restored models need the original key or retraining (ADR-008).
- Cross-machine bitwise reproducibility is not claimed (same environment only).


## Session 4 — 2026-12-01 (P3.0: CI, licensing, execution hardening, backup)

### P3.0 items

- [x] **Private repository + CI.** Remote `oluwap3lumi/axiom-data-studio` verified PRIVATE; secret/PII scan of tree and history before the first push; milestone commit `4353678`. `.github/workflows/ci.yml`: `permissions: contents: read`, every action pinned by commit SHA, `persist-credentials: false`; jobs: Python (ubuntu + windows: `uv sync --locked`, Ruff lint/format, mypy strict, pytest), Web + E2E (ubuntu + windows: API contract sync, lint, typecheck, Vitest, build, Playwright), supply chain (pip-audit 2.9.0 on the locked export, `pnpm audit --prod`, license policy).
- [x] **Licensing.** Official unmodified Apache-2.0 `LICENSE`, `NOTICE`, `license` metadata in every package, `THIRD_PARTY_NOTICES.md`, `scripts/check-licenses.mjs` + `scripts/python_licenses.py` (policy check in CI). Noted: MPL-2.0 (certifi, pathspec, axe-core, lightningcss) and CC-BY-4.0 (caniuse-lite) data; LGPL `@img/sharp-*` (Next image optimisation, not redistributed) flagged for review before P7 packaging. Repository stays private.
- [x] **Execution hardening** (ADR-006): spawned job process per job, hard timeout, cooperative→forced cancellation, memory budget (Windows Job Object / Linux `RLIMIT_AS`, advisory elsewhere), parent-owned staging cleanup, kill-on-runner-death, `runs.resource_usage` (migration 0005), `AXIOM_MAX_CONCURRENT_JOBS`. Explicitly **not** a security sandbox.
- [x] **Backup/restore**: `axiom-admin backup|verify|restore` (SQLite online backup + checksummed blobs + manifest; restore only into an empty directory; integrity + migration).

### CI evidence (actual runs)

| Run | Commit | Result |
|---|---|---|
| 1 | `4353678` | Windows E2E failed: typed input lost to a hydration race → uncontrolled form + hydration waits (`af17713`) |
| 2 | `af17713` | Windows E2E failed: real race (profile 404 before the chained profile job finished; page never refreshed) → bounded polling + unit test (`f9b74fc`) |
| 3 | `f9b74fc` | **all 5 jobs passed** |
| 4 | `4f14c73` | Linux mypy failed (`ctypes.WinDLL` undefined on Linux typeshed) → platform-neutral handles, mypy checked locally with `--platform win32/linux/darwin` (`2bb4238`) |
| 5 | `2bb4238` (run 46761030212) | **all 5 jobs passed**: Python ubuntu (201 passed, incl. isolation tests with `RLIMIT_AS`) and windows (Job Object); Web+E2E ubuntu and windows (Vitest 19, Playwright 6 passed); pip-audit / pnpm audit / license policy passed |

Cross-platform numeric results are not claimed byte-identical; tests use explicit tolerances.

## Session 4 (cont.) — P3.1: method registry, result contract, descriptive statistics

- [x] **Registry + result contract** (ADR-007): `StatMethod` metadata (roles/scales, assumptions, requirements, missing policy, computation, outputs, interpretation rules, limitations, references, library), `StatisticalResult`/`StatEnvelope`; `GET /api/v1/stat-methods[/{id}]`.
- [x] **One execution path:** `run_method` used by API (`POST /dataset-versions/{id}/analysis-runs` → isolated runner job `analysis.run` → `analysis_results` table, migration 0006, envelope artifact; `GET /projects/{id}/analysis-results`, `GET /analysis-results/{id}`), CLI (`axiom methods`, `axiom analyze`) and workflow nodes `analysis.desc.*` (port `statistical_result`). Backups count `analysis_results`.
- [x] **Methods** (docs/methods/descriptive.md): `desc.summary` (grouped, frequency/analytic weights, sample/population conventions, 4 Hyndman–Fan quantile types, t-interval, G1/G2, MAD, CV rules, histograms), `desc.frequency` (Wilson, NULL/NaN kinds, exact native values), `desc.crosstab` (margins, row/col/total %), `desc.missingness` (NULL vs non-finite vs blank, complete cases, patterns), `desc.outliers` (IQR, z, modified z; nothing removed).
- [x] **Validation:** NIST StRD univariate (9 datasets, LRE mean ≥ 15; SD ≥ 13.1, NumAcc3 9.46, NumAcc4 8.25), hand calculations (1e-12), SciPy/NumPy/statsmodels comparisons (1e-9), Hypothesis property tests, undefined/edge/error cases, API = CLI = workflow-node parity.
- [ ] Statistical Lab UI, exports, node inspector support for nested variable configs (P3.5).

| Command | Result |
|---|---|
| `uv run ruff check .` / `ruff format --check` / `mypy` (strict, 97 files) | pass |
| `uv run pytest` | **244 passed** (43 new: `tests/stats/*` 40, `tests/integration/test_api_analysis.py` 3) |
| `pnpm check:types` / `lint` / `typecheck` / `test` | in sync / pass / pass / 19 passed |
| `pnpm check:licenses` | OK (python 53, npm 357) |

Note: a cold `import scipy.stats, statsmodels` takes ~19 s on this Windows machine (first-load file scanning); per-test compute is < 1.5 s.

CI run 46767723086 (commit `604c5e6`, P3.1): **all 5 jobs passed** on ubuntu and windows.

## Session 4 (cont.) — P3.2: KPI contract and diagnostic analytics

- [x] **Metric contract** (`stats/metrics.py`, docs/methods/diagnostic.md): sum / count / count_distinct / mean / ratio with typed filters (Filter-node predicates), declared unit, proportion flag (percentage points), direction. Exact Decimal aggregation for INTEGER/DECIMAL/counts; zero denominator ⇒ undefined.
- [x] `diag.kpi_trend` (periods, explicit empty periods, abs/%/pp change, incomplete-period flag), `diag.breakdown` (shares, Pareto, top-N + other, drill-down via filters, reconciliation), `diag.variance` (additive contributions; symmetric rate/mix decomposition for ratios; reconciliation exact or 1e-9; distinct counts refused), `diag.anomaly` (trailing robust z, past data only).
- [x] Tests: 16 (hand-calculated trend/breakdown/decomposition/anomaly, exact residual 0, Hypothesis rate+mix identity vs NumPy, invalid configs, zero denominators). Full suite **260 passed**; Ruff, mypy (99 files) pass; API types regenerated.
- [ ] Saved (reusable) metric definitions per project and UI — planned with the Statistical Lab (P3.5).

CI run 46769826921 (commit `d3363dc`, P3.2) **failed on Windows E2E**: the first visit to the dataset page compiled the route on demand in the Next dev server (14.3 s under a concurrent profile job), so data arrived ~0.5 s after the 45 s expectation. Fix (`304f186`): CI E2E serves the production build (`dev.mjs --prod`, what users run); no timeouts relaxed. CI run 8 (`304f186`): **all 5 jobs passed**.

## Session 4 (cont.) — P3.3: hypothesis tests (docs/methods/inferential.md)

- [x] t-tests (one-sample, paired, independent Welch default / Student) with Cohen's d / d_z, Hedges' g and noncentral-t intervals; Mann–Whitney (PS, rank-biserial); Wilcoxon signed-rank; one-way ANOVA (classic/Welch; η², ω²; Tukey HSD or Holm-adjusted Welch post-hoc); Kruskal–Wallis (ε², Holm-adjusted pairwise Mann–Whitney); χ² independence (Cramér's V ± bias correction, Cochran check, adjusted residuals); Fisher exact 2×2 (conditional OR + exact CI); seeded bootstrap CI (BCa/percentile/basic, one or two groups); permutation test (exact enumeration or seeded Monte Carlo); multiplicity correction (FWER/FDR); power & sample size (API `POST /power-analysis`, CLI `axiom power`).
- [x] Integrity: explicit design/groups/alternative/α; undefined → null + reason; assumption checks never "confirm" and set `assumption_warning`; non-significance wording; resampling work bounded and seeds recorded.
- [x] Validation (38 tests): R reference outputs (sleep, PlantGrowth, Agresti, tea tasting, p.adjust), NIST StRD ANOVA (LRE ≥ 14.5/12.5/9.5; SmLs07 ≥ 3.8 limited by float64 input representation), statsmodels cross-implementation (1e-10), G*Power sample sizes, definitional checks (noncentral t, noncentral hypergeometric), exact permutation, seeded reproducibility.
- Defects found while testing and fixed: noncentral-t interval failed when SciPy's `nct.cdf` returned NaN in a far tail (bracketing now expands outward from the observed t); importing the stats registry (and openpyxl, which imports NumPy when installed) at job-process start slowed every job and made a cancellation test time-sensitive → lazy imports, and the test now cancels after an explicit "handler started" marker instead of a fixed sleep.
- Not in P3.3 (scheduled): factorial/repeated-measures ANOVA, ordinal trend tests, Hodges–Lehmann intervals, Dunn's test, block bootstrap.

CI run 9 (commit `fafd099`, P3.3): **all 5 jobs passed** on ubuntu and windows.

## Session 4 (cont.) — P3.4: correlation and regression (docs/methods/regression.md)

- [x] `corr.matrix` (Pearson/Spearman/Kendall, pairwise/listwise, Fisher-z intervals, required multiplicity policy), `reg.linear` (numeric/polynomial/categorical predictors, rank-deficiency refusal, conditioned estimation basis with exact back-transformation, HC3, full diagnostics: residual normality, Breusch–Pagan, VIF, condition number, Cook's distance/leverage, Durbin–Watson), `reg.logistic` (explicit event, odds ratios, LR test, pseudo-R², EPV check; separation / non-convergence / single class refused).
- [x] Validation (20 tests): NIST StRD linear least squares (Norris, Pontius, NoInt1/2, Filip, Longley, Wampler1/4 — coefficients, SEs, residual SD, R²), R `lm`/`glm`/`cor.test` on mtcars, logistic score equations, statsmodels HC3, SciPy rank correlations.
- Defect found by NIST Filip and fixed: statsmodels raw-basis QR gave NaN standard errors (negative covariance diagonal) and pinv no correct digits; estimation now uses a centred, power-of-two-scaled basis with exact rational back-transformation (Filip coefficients LRE 13.3, SEs 10.4; Longley SEs 8.0 → 12.9).

CI after P3.4: run for `afd3a7f` failed on ubuntu (Pontius SE LRE 13.1 vs threshold 14.0); run for `11ab514` failed on both runners (Pontius residual SD 13.3 / 13.1). Cause: CPU-specific BLAS/SIMD kernels change the last ~1–1.5 digits between machines. Fix (`a189fd9`): every NIST threshold ≥ 1 digit below the lowest observation, documented per method. CI run 12 (`a189fd9`): **all 5 jobs passed**.

## Session 4 (cont.) — P3.5: advisor, Statistical Lab, exports, workflow conversion (docs/methods/advisor.md)

- [x] Deterministic advisor (`advisor-rules/1`; `GET /stat-advisor/goals`, `POST /dataset-versions/{id}/advisor`): rule table over declared scales + structural facts; no pre-test-based selection; never executes; every recommendation validated and runnable (test).
- [x] Statistical Lab UI (`/projects/{id}/lab`, nav "Statistics"): guided goal → roles → recommendations → review (form with visible defaults, assumptions, requirements, limitations) → run (isolated job) → progressive-disclosure result (key results, assumption checks, charts, tables, provenance) → history; all-methods mode; power & sample size panel.
- [x] Exports (`/analysis-results/{id}/export`: HTML report with sandbox CSP, summary CSV, table CSV with formula neutralisation, JSON) and result → workflow draft (`POST /analysis-results/{id}/workflow`, validated graph).
- [x] Tests: `tests/stats/test_advisor.py` (8), API test (advisor never queues jobs, exports, conversion, name conflict), Vitest `withDefaults` (2), Playwright `p3-lab.spec.ts` (2: full journey with R-matching Welch result in the browser; power = G*Power 64).
- Visual review (light/dark screenshots) found two form issues, fixed: defaults were not shown (fields looked unset) and nested fields were labelled by class name ("VariableRef").

CI run 13 (`8f21377`, P3.5): **all 5 jobs passed** (incl. Lab E2E on ubuntu and windows).

## Session 4 (cont.) — P3.6: validation, benchmarks, P3 gate

### P3 gate evidence (Build.md P3)

| Gate criterion | Evidence |
|---|---|
| Tests/regression vs independent small datasets or published reference values, with tolerances | NIST StRD univariate (9), ANOVA (6), linear least squares (8) with LRE thresholds; R reference outputs (t-tests, Mann–Whitney, Wilcoxon, ANOVA, Tukey, Kruskal–Wallis, χ², Fisher, p.adjust, lm, glm, cor.test); G*Power; statsmodels/SciPy cross-implementations; hand calculations; definitional identities (score equations, noncentral t / hypergeometric inversion). Tolerances stated per test file and in docs/methods/*.md |
| Edge cases: ties, n too small, constant, collinear, missing, zero denominators, paired mismatch | ties (sleep data Mann–Whitney/Wilcoxon, frequency ordering), n < 2 / one-row group → undefined with reason (engine + API), constant data (t, skewness, correlation, outliers MAD = 0), rank-deficient design refused with aliased terms, VIF > 10 flagged, missing (listwise/pairwise/complete pairs counted), zero denominators undefined (metrics, crosstab %), paired mismatch → complete pairs only (`test_paired_mismatch_uses_complete_pairs_only`), separation refused |
| Additive KPI decomposition reconciles | `test_variance_additive_contributions_reconcile_exactly` (residual exactly 0, Decimal), breakdown reconciliation incl. top-N "other", Hypothesis property: rate + mix = Δmean |
| Non-significant result interpretation | `test_non_significance_is_not_evidence_of_no_effect`, E2E asserts "not evidence that H0 is true" in the browser |
| UI and workflow results identical | `test_analysis_run_end_to_end_and_parity` (API runner = CLI = workflow node envelopes); UI renders the stored envelope (E2E shows the R-matching Welch values); result → workflow draft validates |
| No numbers generated by AI | no LLM anywhere in P3; advisor is a fixed rule table (`advisor-rules/1`); all values computed by NumPy/SciPy/statsmodels/DuckDB in the engine |
| P3.1 KPI/pivot/trend/decomposition/outliers/correlation/drill-down | `diag.*`, `desc.crosstab`, `desc.outliers`, `corr.matrix`; drill-down via metric filters (tested) |
| P3.2 guided selector + override, validations, diagnostics, multiplicity, robust SE, no normality-forced method | advisor + all-methods mode + editable config; Holm/BH (correlation, post-hoc, `test.p_adjust`); HC3; regression diagnostics; advisor never uses pre-tests |
| P3.3 result cards, docs, registered nodes reproducible from saved configs | Lab result view, `docs/methods/{descriptive,diagnostic,inferential,regression,advisor}.md`, `analysis.<id>` nodes, saved parameters → workflow |

Also verified: hard cancellation of a long CPU-bound bootstrap in a job process (`cancel_forced`, staging removed, no partial result) and a memory budget stopping a large BCa bootstrap (`memory_limit_exceeded`) — `tests/integration/test_stats_resources.py`. Build.md route `POST /projects/{id}/analysis-runs` added alongside the version-scoped route.

### Benchmarks (`uv run python scripts/benchmark_stats.py`; i7-10510U 4C/8T, Windows 11, Python 3.11.17; synthetic seeded data; fresh process per scenario, times include cold SciPy/statsmodels imports)

| Scenario | Rows × cols | Seconds | Peak RSS |
|---|---|---|---|
| desc.summary, 10 vars × 20 groups | 1,000,000 × 11 | 8.0 | 356 MiB |
| desc.summary, wide | 100,000 × 50 | 3.9 | 202 MiB |
| desc.frequency, 500k distinct | 1,000,000 × 1 | 5.4 | 241 MiB |
| desc.crosstab 50 × 50 | 1,000,000 × 2 | 0.2 | 79 MiB |
| Welch t | 1,000,000 × 2 | 4.2 | 169 MiB |
| ANOVA 20 groups + Tukey | 1,000,000 × 2 | 5.7 | 268 MiB |
| corr.matrix 30 vars (435 pairs) | 100,000 × 30 | 4.3 | 185 MiB |
| reg.linear 10 numeric + 10-level factor | 1,000,000 × 12 | 17.5 | 1,435 MiB |
| reg.logistic 10 predictors | 200,000 × 11 | 5.0 | 285 MiB |
| bootstrap percentile, 9,999 resamples | 100,000 × 1 | 16.0 | 692 MiB |
| bootstrap BCa, 9,999 resamples | 20,000 × 1 | 8.6 | 905 MiB |
| diag.variance, exact decimal | 1,000,000 × 3 | 0.3 | 88 MiB |

Defects found by benchmarking and fixed: OLS 1M took 124 s (statsmodels VIF refits one regression per term; full n×p SVDs for rank and condition number) → closed-form VIF from the correlation matrix (verified against statsmodels to 1e-9) and rank/condition from the p×p QR factor (identical singular values): **17.5 s**; logistic 18.2 → 5.0 s (lighter statsmodels imports); BCa's O(n²) jackknife made a 100k-row bootstrap take 200 s → BCa is bounded (n ≤ ~44,700) with an explicit error recommending percentile/basic.

CI run 14 (`9f16927`): Linux Python failed in the new memory-budget test — under `RLIMIT_AS` the budget ran out while SciPy loaded a shared library (`ImportError: failed to map segment from shared object`), which the job process reported as `internal_error`. Fix: allocation failures surfacing as loader/OS errors (ENOMEM, "failed to map segment", chained `MemoryError`) are classified as `memory_limit_exceeded` when a budget is active; unit test uses the exact CI error text. The other 4 jobs passed. CI run 15 (`944797b`): **all 5 jobs passed** on ubuntu and windows — final P3 commit verified.

Known limitations (P3): OLS on 1M rows peaks at ~1.4 GB (design copies; fine within the 4 GB default job budget); end-to-end UI timings not benchmarked; factorial/repeated-measures ANOVA, interactions/splines, Firth/multinomial/ordinal logistic, Dunn, Hodges–Lehmann, block bootstrap and saved metric definitions are scheduled, not claimed.

## Session 3 — 2026-12-01 (P2: workflows, transformations, SQL, lineage)

### P2 items

- [x] **P2.1** Versioned IR + canonical digest (layout excluded), typed node registry, planner (structure, ports, cycles, schema inference), deterministic executor (fail-fast, skipped descendants, cancellation, failure-with-evidence), cache (type/version/config/input digests/env; verified hits), provenance (node runs, artifacts, lineage edges), immutable revisions, pinned sources; CLI `axiom validate|run|export-sql` with explicit inputs.
- [x] **P2.2** 16 nodes (source, select, drop, rename, cast, filter, missing, deduplicate, sort, derive, aggregate, join, union, quality gate, profile, export). Schema/row-count changes recorded; join cardinality measured with unmatched/null-key counts and many-to-many detection (fail by default); currency kept exact as decimal with units; derived-unit rules; quality gate stops downstream.
- [x] **P2.3** React Flow editor: palette (click/drag), typed handles with connection validation, schema-driven inspector with inferred column pickers, autosave + live validation, save revision/run, live node status, problems/run/output panels with previews, downloads and diagnostics, per-node SQL export; dataset Lineage tab.
- [x] **P2.4** SQL workspace: SQLGlot positive allowlist; approved snapshots loaded by trusted code into an isolated subprocess; external access disabled and configuration locked before user SQL; row cap; hard timeout; runs recorded with pinned digests; UI page.
- [x] **P2.5** Portable manifest (no data/paths), CLI replay with digest verification, DuckDB SQL emitter for the relational subset with explicit blockers/limitations.

### P2 gate evidence

| Gate criterion | Evidence |
|---|---|
| orders ⋈ customers → validated aggregate → export gives independently expected totals | `test_revenue_by_segment_matches_hand_computed_totals` (Retail 396.50 / 4, Wholesale 160.00 / 2, unmatched 95.00 / 1; exact decimal, unit USD); same through API+runner (`test_workflow_gate_end_to_end`) and the browser (`p2-workflow.spec.ts`) |
| Cache replay works | engine and API tests: second run hits cache for deterministic nodes with identical digests; export never cached; config change invalidates downstream; `use_cache=false` reproduces identical digests |
| Invalid graph / cycles / type mismatch rejected | `test_structural_errors`, `test_port_type_mismatch_and_duplicate_inputs`, `test_semantic_errors` (9 cases), join key type mismatch, API 422 on cyclic revision |
| Many-to-many detected | `test_unintended_many_to_many_is_detected` (fails; runs when declared, 9 pairs) and `test_duplicate_lookup_key_violates_expected_cardinality` |
| Dataset versions pinned | `latest` resolved once at submission and recorded in `runs.input_manifest.sources`; manifest pins digests; CLI refuses mismatched inputs |
| Failed node prevents descendants | `test_fail_fast_skips_independent_branches`, quality gate stop test, API failed-run test |
| Cancellation / restart | engine cancellation before/during run; queued workflow cancel via API; `test_restart_interrupts_unfinished_workflow_nodes` (crash → interrupted job + node runs → retry succeeds) |
| SQL malicious file read / multi-statement / extension / metadata blocked; legitimate bounded SELECT succeeds | `tests/security/test_sql_workspace.py`: 25 attack queries rejected by policy; runtime lockdown independently blocks file reads (no data leaked); timeout kill; oversized table refused; legitimate queries succeed with row cap; API + browser checks |
| UI and CLI results agree | `test_cli_and_runner_agree_and_sql_matches`: byte-identical output digests for every node between API/runner and CLI on the same manifest + downloaded inputs; emitted SQL returns identical rows |
| Lineage connects source to outputs | API lineage from the orders snapshot reaches the exported file through paid → joined → by_segment → export |

### Commands executed (final run) and results

| Command | Result |
|---|---|
| `uv sync --locked`, `corepack pnpm install --frozen-lockfile` | OK |
| `corepack pnpm check:py` | Ruff lint/format OK; mypy strict: no issues in 82 files; **pytest 190 passed** (1 Starlette `httpx2` deprecation warning) |
| `corepack pnpm check:types` | in sync |
| `corepack pnpm lint` / `typecheck` / `test` / `build` | pass; Vitest 17 passed; production build OK |
| `corepack pnpm test:e2e` | **6 passed** (P0/P1 journeys + visual workflow build/validate/run/inspect + SQL workspace) |

### Defects found and fixed this session

- **SQLite `database is locked` under concurrency** (found by the editor E2E: browser + runner writing concurrently). Deferred read-then-write transactions fail instantly in WAL mode; write transactions now use `BEGIN IMMEDIATE` (every transaction of a write session, including after commits). Regression test: 240 concurrent read-then-write transactions, previously 79/120 failed.
- Join error classification was contradictory (labelled many-to-many with 0 keys duplicated on both sides) → distinguished per-key fan-out from one-sided duplicates.
- Planner hid all inferred schemas when any node was incomplete → the editor had no column choices mid-edit; inference now continues for valid nodes.
- Stale node runs after a crash stayed `pending/running` → recovery marks them `interrupted`.
- Several accessibility issues surfaced by tests (label/name collisions) → explicit accessible names.

### Remaining limitations / debt

- CI never executed; Linux not verified locally. No per-node subprocess isolation for workflow execution (SQL workspace queries are isolated). Lineage is artifact-level, not column-level. Emitted SQL is DuckDB-only; Python/notebook export is P7. Workflow outputs are artifacts; publishing a workflow output as a new dataset version is not yet a node. React Flow canvas keyboard editing relies on React Flow defaults plus inspector controls; a full keyboard-only graph-building flow is not yet provided.

### Next task — P3

KPI definitions (numerator/denominator/unit/grain), pivot/cross-tab, trend and additive/ratio decomposition with exact reconciliation; guided test selector with Welch/paired t, Mann-Whitney, chi-square/Fisher, ANOVA, Pearson/Spearman, OLS/logistic (SciPy/Statsmodels) as registered nodes with assumptions, effect sizes, intervals and multiplicity correction; verified against published/independent reference values.

## Session 2 — 2026-12-01 (P1 gate)

### P1 items

- [x] **P1.1** CSV, **XLSX** (worksheet + header-row selection; cached values only with formula/missing-cache warnings; macro-enabled, encrypted, legacy and unsafe containers rejected; 500 MiB expansion cap; external links not resolved; defusedxml) and **Parquet** (typed schema, nested types as text, encrypted rejected). Format detected from content and must match the extension. Explicit schema override for all formats. Raw bytes preserved; located rejection evidence for every format.
- [x] **P1.2** Immutable snapshots, typed schema with units, version history, digests, import options (incl. `skip_rows`, sheet/header row, format) recorded; import/profile/quality jobs share the engine.
- [x] **P1.3** Catalog + paginated preview; exact profile; **seeded sampled mode** with explicit metadata; histograms, box summaries, frequency charts, Pearson correlation (paired *n*, constant handling), **scatter** (exact n, labelled seeded sample beyond 2,000 points); **quality rules** (not-null, unique, numeric/temporal range, allowed values, import type conformance) with issue counts, denominators, thresholds and capped evidence.
- [x] **P1.4** Profile JSON/CSV/HTML and quality JSON/CSV exports (formula-injection-safe CSV, static sandboxed HTML), normalized Parquet download; reports linked to version and run; data reopens after restart; bounded previews/charts/scatter.

### P1 gate evidence

| Gate criterion | Evidence |
|---|---|
| Import each supported format using equivalent fixtures | `tests/golden/test_format_equivalence.py` (engine) and `test_xlsx_and_parquet_imports_match_csv` (API→runner): CSV, XLSX and Parquet produce identical snapshot content, schema and profile |
| Unicode, quoted CSV, nulls, duplicate keys, malformed rows, invalid dates | golden fixture (`Nörd`, `"South, Coastal"`, nulls, duplicate order 1004) + `orders_malformed.csv` (invalid date, non-numeric, extra column, escaped quotes), UTF-16/Latin-1 fixtures, preamble lines |
| Large/unsafe input | upload limit (413), XLSX container rejections (macros, traversal, expansion cap, not-Excel), legacy/encrypted Office, encrypted/truncated Parquet, NUL bytes, format mismatch |
| Row count, exact null/distinct/duplicate counts, known statistics | `test_profile_golden.py` (hand-derived + Python `statistics`), `test_quality_golden.py` (hand-derived counts and row numbers) |
| No source mutation | SHA-256 of sources asserted unchanged in ingestion and equivalence tests; raw download equals original bytes |
| Compare by schema and content, not bytes | equivalence tests compare `ORDER BY ALL` row content and schema |
| UI create → import → profile → download works and persists | Playwright: 5 journeys incl. reload; restart persistence test; live launcher restart smoke (session 1) |
| Benchmark 100k and 1M rows | below |

### Benchmarks (i7-10510U 4C/8T, 15.8 GB, Windows 11, Python 3.11.17, DuckDB 2.0.1; 10 columns, seed 42, exact mode)

| Path | Rows | Elapsed | Peak working set |
|---|---|---|---|
| Engine: import + profile (`scripts/benchmark.py`) | 100,000 | **1.09 s** (import 0.30, profile 0.79) | 81.1 MiB |
| Engine: import + profile | 1,000,000 | **3.38 s** (import 0.71, profile 2.67) | 202.7 MiB |
| End to end: upload+inspect → import job → profile job (`scripts/benchmark_api.py`, in-process ASGI client) | 100,000 | **1.51 s** | 143.3 MiB |
| End to end | 1,000,000 (67 MB CSV) | **4.38 s** (upload 1.41, import 0.91, profile 2.06) | 265.0 MiB |

Provisional target (100k × 10 import + exact profile < 15 s; 1M rows without OOM) is met on this machine. End-to-end peak memory includes the benchmark client holding the whole file in memory to send it. Timings vary between runs (session 1 measured 2.54 s / 3.37 s for the engine path). Not measured: wide tables (hundreds of columns), very high-cardinality text, Linux.

### Commands executed (final run) and actual results

| Command | Result |
|---|---|
| `uv sync --locked`, `corepack pnpm install --frozen-lockfile` | OK |
| `corepack pnpm check:py` | Ruff lint + format OK; mypy strict: no issues in 58 files; **pytest 101 passed** (1 Starlette `httpx2` deprecation warning). Then +2 script smoke tests added → 103 (`uv run pytest`) |
| `corepack pnpm check:types` | in sync |
| `corepack pnpm lint` / `typecheck` | pass |
| `corepack pnpm test` | Vitest 17 passed |
| `corepack pnpm build` | production build OK |
| `corepack pnpm test:e2e` | **5 passed** (CSV journey, malformed rejects, CSRF, XLSX worksheet/header-row journey, quality + exports + scatter + sampled re-run) |

### Defects found and fixed this session

- DuckDB's sniffer silently skipped leading lines (`SkipRows`) that the code ignored → inspection and import read files differently (CSV preambles; XLSX title rows). Now an explicit, recorded, user-editable `skip_rows`; worksheet-derived CSV never auto-skips. Regression tests added.
- openpyxl rejected staged uploads (no `.xlsx` suffix) — only visible through the API path; workbooks are now opened from a file handle.
- Profile-level warnings (e.g. `sample_not_needed`) were not shown in the UI; now displayed.
- Benchmark script still used a renamed contract (scripts were outside type checking) → smoke tests now execute both benchmark scripts.
- Raw rejected-line text carried a stray newline from DuckDB → stripped.

### Remaining limitations / debt

- CI never executed; Linux not verified locally.
- Single runner; no subprocess isolation or hard per-job memory/time limits.
- XLSX: empty strings and empty cells are both missing; merged cells yield values only in the top-left cell; rejected-record raw text is Axiom's rendering of cached values.
- Orphaned blobs are reported, not deleted (needs an approved GC procedure); no backup/restore; no third-party notices file; license undecided.
- `scripts/` are smoke-tested but not under mypy.

### Next task — P2 (visual workflows, transformations, SQL, lineage)

Start with **P2.1**: versioned workflow IR (Pydantic), graph validation (cycles, unknown nodes, port types, pinned dataset versions), typed node registry with `describe/validate/execute`, deterministic executor with fail-fast + skipped descendants, persisted immutable revisions, run/node-run records, cache keys, and a CLI `validate`/`run` against explicit inputs — before any React Flow UI.

## Session 1 — 2026-12-01

### Environment (inspected)

- Windows 11 Pro (10.0.26300), PowerShell + Git Bash, VS Code. Intel i7-10510U (4 cores / 8 threads), 15.8 GB RAM, SSD.
- uv 0.13.0; project Python = uv-managed CPython 3.11.17 (system default is 3.14.5, not used). Node 24.20.0; pnpm 12.25.1 through corepack (no global install); git 2.54.
- **Note:** the user's home directory is itself a git repository with this project untracked inside it. A separate repository was initialised in the project folder (`git init -b main`). Nothing has been committed.

### P0 — Foundation

- [x] **P0.1** Monorepo per Build.md §3.1, `uv.lock`, `pnpm-lock.yaml`, root scripts, `.gitignore`, `.env.example`, README, ADR-001/002/003, this log, `CLAUDE.md` (imports `AGENTS.md`).
- [x] **P0.2** FastAPI `/api/v1/health`; typed project create/list/get; SQLAlchemy + Alembic (`0001_core`, `0002_datasets`) on SQLite WAL/FK/busy-timeout; persistent local token auth; trusted hosts; error envelope with request IDs; job/run schema with state machine, atomic claim, lease/heartbeat, cooperative cancel, stale-lease → `interrupted`, retry linkage; runner; launcher (`scripts/dev.mjs`) with port checks, migration, health wait and process-tree shutdown.
- [x] **P0.3** Next.js project list/create/open using the real API via BFF; navigation shows only working routes; loading/error/empty states; generated TS types + drift check.
- [~] **P0.4** Test/lint/typecheck/build commands, Vitest, Playwright E2E with a real project journey, deterministic generator (seed 42), CI workflow (Linux + Windows smoke). **Gap: CI has not run** (nothing pushed; no approval to push).

**P0 gate evidence:** launcher started UI/API/runner on loopback; project persisted across a launcher restart (manual smoke, and `test_projects_persist_across_restart`); health works unauthenticated; unauthenticated/wrong-token → 401; invalid IDs → 422; unknown → 404; untrusted Host → 400; BFF rejected missing CSRF, foreign Origin and rebinding Host (403) and traversal (400); token string found in 0 files under `apps/web/.next/static`; all commands pass (below). After stopping the launcher no Axiom processes or listeners remained.

### P1 — Ingestion, catalog, profiling (first slice)

- [~] **P1.1** CSV: streaming size limit + checksum + staging; encodings UTF-8/UTF-16(BOM)/Latin-1; delimiter/quote/header detection with explicit override; schema confirmation (rename, retype, decimal p/s, unit, exclude); ZIP/Parquet/NUL/empty rejection; raw bytes preserved; line-numbered reject evidence. **Gaps:** XLSX and Parquet import not implemented.
- [x] **P1.2** Immutable Parquet snapshots (content-addressed, read-only), typed schema incl. units, version history with parent links, digests, import options recorded, job status/retry; import and profile run through the shared engine in the runner.
- [~] **P1.3** Catalog + paginated preview; exact profile with all listed statistics, histograms, box summaries, frequency charts, Pearson correlation with paired *n* and constant handling. **Gaps:** scatter plots, sampled mode, data-quality rules (not-null/unique/range) with issue counts.
- [~] **P1.4** Downloads of normalized Parquet, raw source, profile JSON, reject evidence; reports persisted and linked to version and run; data reopens after restart; bounded previews/chart payloads. **Gaps:** profile/quality CSV and HTML exports.

### Commands executed and actual results (final run of this session)

| Command | Result |
|---|---|
| `uv sync --locked` | OK (38 packages) |
| `corepack pnpm install --frozen-lockfile` | OK |
| `corepack pnpm check:py` → `ruff check .`, `ruff format --check .`, `mypy`, `pytest` | all pass — mypy strict: no issues in 46 files; **pytest: 60 passed**, 1 warning (Starlette recommends `httpx2`) |
| `corepack pnpm check:types` | in sync |
| `corepack pnpm lint` / `typecheck` | pass (0 warnings) |
| `corepack pnpm test` (Vitest) | **17 passed** |
| `corepack pnpm build` | Next.js 16.4.6 production build succeeded |
| `corepack pnpm test:e2e` (Playwright, Chromium) | **3 passed**: full create→import→schema→snapshot→profile→preview→download→reload journey; malformed rows rejected with evidence; cross-origin mutation blocked |

### Benchmark (engine only: inspect + import + exact profile; excludes upload/HTTP/queue overhead)

`uv run python scripts/benchmark.py --rows 100000 --rows 1000000` — synthetic orders, 10 columns, seed 42, DuckDB threads=4, each size in a fresh process; i7-10510U, 15.8 GB, Windows 11, Python 3.11.17, DuckDB 2.0.1:

| Rows × cols | CSV size | Import | Profile | Import + profile | Peak working set |
|---|---|---|---|---|---|
| 100,000 × 10 | 6.7 MB | 0.76 s | 1.78 s | **2.54 s** | 80.7 MiB |
| 1,000,000 × 10 | 67.1 MB | 0.74 s | 2.62 s | **3.37 s** | 202.7 MiB |

The provisional target (100k × 10 import + profile < 15 s) is met for the engine path on this machine. An earlier run measured 1.00 s / 3.74 s, so timings vary between runs. End-to-end timing through the API/runner was not benchmarked.

### Defects found and fixed this session (via tests, review or screenshots)

- SQL alias collision with a user column named `b` (histogram/top-values queries) → positional GROUP BY; adversarial-name test added.
- DuckDB strict sniffer collapsed a file with one malformed row into a single column → tolerant fallback with an explicit `inconsistent_rows` warning.
- Latin-1 upload rejected by default UTF-8 inspection → upload kept with `inspection_error`, re-inspect supported, plus an `invalid_utf8` hint.
- FIFO claim ordering tied on Windows clock resolution → ordered by SQLite `rowid`.
- Variance displayed in "USD" → now squared units (USD²).
- Reject messages exposed internal names (`"c3"`) → mapped to the user's column names.
- Benchmark peak memory reported 0.0 MiB (64-bit handle truncation in ctypes) → fixed before recording numbers.
- Panels lacked accessible names → labelled regions.
- `next dev` wrote `apps/web/AGENTS.md` → disabled (`agentRules: false`) and removed; root `AGENTS.md` verified unchanged.

### Known limitations / technical debt

- Single runner, no subprocess isolation or hard memory/time limits per job yet (DuckDB `memory_limit` is a target). No hard timeout kill.
- Orphaned blobs possible if a crash happens between blob commit and the metadata transaction; reconciliation/GC not implemented.
- Upload API uses a raw streamed body instead of multipart (ADR-002).
- No backup/restore, no third-party notices file, no license (owner decision).
- Profile is exact only; very wide tables (correlation capped at 20 numeric columns) and very high-cardinality columns are not yet benchmarked.
- Rejected-row evidence stores raw source lines locally (by design, shown only to the user).
- `starlette.testclient` deprecation (switch to `httpx2` later). CI workflow written but never executed.
- `@tanstack/react-table` bundled "skills" docs left unapproved in pnpm (no effect).

### Blockers

None for continuing locally. Running CI requires the owner to approve pushing to a remote.

### Next task

Finish the P1 gate:
1. Data-quality checks (not-null, uniqueness, type/range) with issue counts and capped evidence, as a registered engine method with tests.
2. Profile/quality export as CSV (spreadsheet formula-injection safe) and a simple HTML summary.
3. XLSX (openpyxl, cached values only, expanded-size cap, no external links) and Parquet import with equivalent fixtures; schema+content equivalence checks across formats.
4. Sampled profile mode with explicit metadata; scatter plot.
5. End-to-end benchmark through API/runner; orphan-blob reconciliation; run CI after push approval.
