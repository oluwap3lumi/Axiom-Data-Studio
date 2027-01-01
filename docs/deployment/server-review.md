# Server deployment review (P8.5)

This review covers running Axiom in server mode for a team: OIDC sign-in, PostgreSQL metadata, S3-compatible object storage, and one or more API hosts and runners. It says what Axiom provides, what the operator must provide, and what has been measured.

**Axiom is not certified or "enterprise ready".** The evidence is listed below. So are the open items in the [multi-user threat model](../security/multi-user-threat-model.md) that must be closed, or knowingly accepted, before exposing a deployment to the internet. No deployment has been made from this repository; publishing or deploying needs the owner's approval.

## Layout

```
browser ──TLS──► reverse proxy (TLS, HSTS, rate limits)
                    └──► Next.js web/BFF (127.0.0.1:3000)  ── service token + session cookie ──►
                           API processes (127.0.0.1:8000, …)  ──► PostgreSQL (TLS)
                           runner processes (one per pool)    ──► S3-compatible storage (TLS)
```

- **Loopback only.** The API refuses to bind to anything but loopback, and the browser never talks to it directly. The BFF adds the service token and checks same-origin and CSRF on every change.
- **Several API hosts.** Each host runs its own BFF and API pair behind the proxy. All hosts share:
  - `AXIOM_DATABASE_URL`;
  - the S3 settings;
  - `AXIOM_SERVICE_TOKEN`, `AXIOM_SECRETS_KEY`, `AXIOM_SIGNING_KEY` and `AXIOM_METRICS_TOKEN`.
- **Runners.** Runners need no inbound ports. Run them on Linux with the shipped systemd unit, one OS user and `AXIOM_HOME` per pool: **[runner.md](runner.md)** (ADR-015, ADR-018, ADR-026). Server mode refuses jobs without the sandbox and cgroup limits.
- **Object storage.** Private bucket, encryption confirmed per upload, start-up exposure checks, versioning, and owner-approved deletion of unreferenced content: **[object-storage.md](object-storage.md)** (ADR-024).
- **Database roles.** The API connects as the app role and the runners as the worker role, both with `AXIOM_DATABASE_MIGRATIONS=external`; only `axiom-migrate` uses the owner role. Setup, TLS, pools and the upgrade path: **[postgresql.md](postgresql.md)** (ADR-023).

## Reverse proxy

Use the tested nginx configuration in `deploy/nginx/` and follow **[https-reverse-proxy.md](https-reverse-proxy.md)** (ADR-021). In short:

- **TLS.** TLS 1.2 and 1.3 with a certificate for `AXIOM_PUBLIC_URL`. Port 80 only redirects to the fixed https address. `AXIOM_PUBLIC_URL` must be an `https://` origin; both servers refuse anything else, and loopback http needs the test-only `AXIOM_ALLOW_LOOPBACK_HTTP=1`. Cookies are then `__Host-` with `Secure`.
- **HSTS.** Sent by nginx and by the web server on https requests (`AXIOM_HSTS_*`). Start with a short max-age; add `includeSubDomains` only if every subdomain is HTTPS.
- **Client address and scheme.** nginx, as the outermost proxy, *replaces* `X-Forwarded-For` with the address it saw and `X-Forwarded-Proto` with `https`. Set `AXIOM_TRUSTED_PROXY_HOPS=1` on the web server (required with an https address). The web server redirects or refuses any request that did not arrive over https at the public host. Axiom uses only the entry added by the outermost trusted proxy; entries the client wrote never count.
- **Rate limits.** Axiom limits each signed-in user (`AXIOM_RATE_LIMIT_READS_PER_MINUTE`, `..._WRITES_PER_MINUTE`) and each client address on sign-in, and locks an address out after `AXIOM_SIGNIN_LOCKOUT_FAILURES` failed sign-ins (ADR-019). These limits are per API process. Also limit requests per address at the proxy (for example nginx `limit_req` on `/api/` and stricter on `/api/axiom/auth/`), which also covers unauthenticated floods. Lock *accounts* in the identity provider (Keycloak: Brute Force Detection), because Axiom never sees passwords.
- **Body size and timeouts.** Keep `client_max_body_size` slightly above `AXIOM_MAX_UPLOAD_BYTES`, so Axiom reports its own limit. Timeouts are set per location in `axiom.conf`.
- **Paths not to expose.**
  - nginx returns 404 for all of `/api/v1/` and for `/api/axiom/metrics`, and the BFF refuses the metrics path too. Scrape metrics on each host over loopback, or through the private metrics block in `axiom.conf`, with the token.
  - Probe `/api/v1/ready` and `/api/v1/health` on the API's loopback address. They show only check names and booleans.

## Processes (systemd example, Linux)

Run each process as its own unprivileged user, with the environment from a root-owned `0600` file:

```ini
[Service]
User=axiom-api
EnvironmentFile=/etc/axiom/api.env
ExecStart=/opt/axiom/.venv/bin/axiom-api
NoNewPrivileges=yes
ProtectSystem=strict
ProtectHome=yes
PrivateTmp=yes
ReadWritePaths=/var/lib/axiom
RestrictAddressFamilies=AF_INET AF_INET6 AF_UNIX
Restart=on-failure
```

Runners: use `deploy/runner/axiom-runner@.service` (one instance per pool) and `deploy/runner/provision-pool.sh`, following **[runner.md](runner.md)**. The unit sets the pool's user and `AXIOM_HOME`, `AXIOM_JOB_SANDBOX=required` and `AXIOM_JOB_CGROUP=required`, `Delegate=memory pids cpu`, `MemoryMax`, `TasksMax`, `CPUQuota`, systemd sandboxing and an IP allowlist, and runs `axiom-runner --check` before starting. `ExecStart` must start the runner directly, not through a shell or `uv run`: the runner must be the only process in the service's cgroup, because it moves itself into the leaf `axiom-runner` and creates job cgroups beside it.

Check after start: the log line `runner ... started (...)` reports `enforcement=hard: cgroup v2 memory.max ...`, and each run's `resource_usage` shows `sandbox.mechanism` = `landlock …`, `sandbox.system_calls` (seccomp) and `cgroup.limits` with `memory.max`, `pids.max` and `cpu.max`.

The scheduler should run on one API host only (`AXIOM_SCHEDULER`). Occurrences are idempotent, but one ticker is simpler to reason about.

## Keys and secrets to keep (and back up separately from data backups)

Full inventory, delivery from a secret manager, rotation runbook and compromise response: **[secrets.md](secrets.md)** (ADR-025). Server mode requires `AXIOM_SECRETS_KEY` and `AXIOM_SIGNING_KEY` from you; the key files below are local mode only.

| Secret | Where | If lost |
| --- | --- | --- |
| `AXIOM_SECRETS_KEY` (or `secrets/connector_key`) | env / key file | stored connector passwords and tokens cannot be decrypted; enter them again |
| `AXIOM_SIGNING_KEY` (or `secrets/artifact_signing_key`) | env / key file | new outputs are signed with a new key; list the old public key in `AXIOM_SIGNING_TRUSTED_KEYS` so old signatures still verify |
| `secrets/model_signing_key` | key file | saved models cannot be loaded; retrain |
| `AXIOM_SERVICE_TOKEN` | env, shared by BFF and API | generate a new one and restart both |
| `AXIOM_OIDC_CLIENT_SECRET` | env | rotate at the identity provider |
| `AXIOM_METRICS_TOKEN` | env, shared with the scraper | generate a new one |
| database and S3 credentials | env | rotate at the provider |

`axiom-admin backup` archives contain project data but **none** of these. Backups are signed (`manifest.sig.json`) and, with a recipient key, encrypted (ADR-020).

Encryption keys:
- **Create the key pair once, on an offline or administrator machine:** `axiom-admin backup-keygen backup-identity.key`. It prints the public key and writes the private key with owner-only permissions.
- **On backup hosts:** set `AXIOM_BACKUP_RECIPIENT=<public key>` and `AXIOM_BACKUP_ENCRYPTION=required`. They can then encrypt but never decrypt, so a compromised host cannot read earlier backups.
- **Keep the private key offline**, in two places, for example a password manager and a sealed copy. **Without it, encrypted backups cannot be restored.**

| Key | Where | If lost |
|---|---|---|
| backup identity (private key) | offline, never on servers | encrypted backups cannot be restored; create a new pair and take a new backup at once |

Backups, off-site copies, retention, RPO/RTO and the restore runbook: **[docs/operations/backup-and-recovery.md](../operations/backup-and-recovery.md)** ([ADR-028](../adr/ADR-028-backup-disaster-recovery.md)). In short:

```bash
axiom-admin backup /var/backups/axiom --push       # encrypted, signed, copied to a locked off-site bucket
axiom-admin verify /var/backups/axiom/axiom-backup-<UTC>.zip.enc --require-signature    # no key needed
sh deploy/backup/restore-drill.sh                  # monthly: pull, verify, restore into scratch, check
```

- Each archive has a detached Ed25519 signature (`.sig.json`) that is checked before decryption; restore refuses archives that are not signed by a trusted key (`--public-key` on the recovery machine).
- Plaintext is staged only in a private 0700 directory (`AXIOM_BACKUP_WORK_DIR`) and removed afterwards, including after a failure or SIGTERM. Put it on an encrypted volume: removal is an ordinary delete.
- Keep backups on access-controlled storage: encryption hides content, not the fact or size of a backup.

## Monitoring

Full guide: **[docs/operations/observability.md](../operations/observability.md)** ([ADR-027](../adr/ADR-027-production-observability.md)).

- **Logs.** Set `AXIOM_LOG_FORMAT=json` (the default in server mode). Every line carries `service` and, where relevant, `request_id`, `trace_id`, `project_id`, `job_id` and `run_id`. The `trace_id` is nginx's `$request_id`, so the proxy's access log, the API's lines and the jobs a request queued share it. The API's error answers include the `request_id`, so a user's report can be matched to a log line. Logs never contain row values, SQL text, tokens or exception messages.
- **Health.** Probe `/api/v1/live` for restarts and `/api/v1/ready` for traffic, on the API's loopback address.
- **Metrics.** Scrape `GET /api/v1/metrics` with `Authorization: Bearer $AXIOM_METRICS_TOKEN` from every API host, using `deploy/monitoring/prometheus/prometheus.yml`. Load the rules from `deploy/monitoring/prometheus/rules/`, route them with `deploy/monitoring/alertmanager/alertmanager.yml`, and import the Grafana dashboard from `deploy/monitoring/grafana/`. Runners and maintenance commands report through the database, so runner hosts need no metrics port.

- **Audit.** Full guide: [docs/operations/audit.md](../operations/audit.md) ([ADR-029](../adr/ADR-029-audit-tamper-evidence.md)). Run `axiom-admin audit-checkpoint` hourly on an operations host with its own key (`AXIOM_AUDIT_SIGNING_KEY`) and a locked external bucket (`AXIOM_AUDIT_S3_*`, `deploy/audit/`), and `axiom-admin audit-verify --segments` daily; it exits 1 on any tampering. The external checkpoints are what reveal a rewritten or replaced database; keep the key and the bucket out of the database administrators' hands (open item 5).

## Signed outputs

Report renders, workflow exports and backups are signed with the deployment key ([ADR-017](../adr/ADR-017-observability-signing-load.md)).

- Publish the public key (`axiom-admin signing-key`, or `GET /api/v1/signing-key` when signed in) to anyone who must check downloads.
- Downloads are checked outside Axiom with `axiom-admin verify <file> --signature <file.sig.json> --public-key <key>`.
- A valid signature means "this deployment produced these bytes". It does not mean the analysis is right.

## Upgrades

1. Back up and verify the backup.
2. Wait for running jobs to finish (or accept that they stop), then stop the runners. Queued jobs wait. A job that was running when its runner stopped becomes `interrupted` once its lease expires; retry it from the run/log panel (or `POST /api/v1/jobs/{id}/retry`).
3. Install the new version on every host, then run `axiom-migrate` once with the owner role (`AXIOM_DATABASE_MIGRATION_URL`; [postgresql.md](postgresql.md#8-upgrades-and-migrations)). With `AXIOM_DATABASE_MIGRATIONS=external` the API and runner refuse to start until the schema is current; with `startup` the first API start migrates.
4. Start the API hosts and check that `/api/v1/ready` reports `schema: true`. Then start the runners.

Downgrades are not supported; restore the backup instead.

## Load evidence (this computer)

`scripts/load_test.py` starts real API and runner processes in server mode on PostgreSQL + S3 (the Docker test services). It then simulates signed-in users, each with their own project and a weighted mix of actions: browse, preview, read the profile, read-only SQL, upload + import, profile run and REST connector load. Think time between actions is 0.5–2 s. See [ADR-017](../adr/ADR-017-observability-signing-load.md) for what it leaves out: the BFF, the proxy, a real identity provider, browsers, and networks between hosts.

Measured 2026-12-28 on one laptop: Intel i7-10510U, 4 cores / 8 threads, 15.8 GB RAM, Windows 11, Python 3.11.17. PostgreSQL 18.7 and SeaweedFS ran in Docker Desktop on the same machine, and so did the load generator. Setup: 2 API processes, 4 runners with process isolation (no file or network sandbox on Windows), 20,000-row synthetic CSVs, 120 s per level. Command:

```powershell
uv run python scripts/load_test.py --users 10 --users 25 --users 50 --duration 120 --api 2 --runners 4 --out docs/benchmarks/load-test-windows.json
```

Raw results: [`docs/benchmarks/load-test-windows.json`](../benchmarks/load-test-windows.json).

| | 10 users | 25 users | 50 users |
| --- | --- | --- | --- |
| Requests (rate) | 251 (1.73/s) | 347 (1.61/s) | 365 (1.18/s) |
| Errors | 0 | 0 | 0 |
| List projects p50 / p95 | 0.14 / 0.37 s | 1.15 / 2.12 s | 2.78 / 5.79 s |
| Preview (100 rows) p50 / p95 | 0.40 / 0.76 s | 1.36 / 3.02 s | 3.11 / 5.96 s |
| Read-only SQL (group-by on 20k rows) p50 / p95 | 2.42 / 3.51 s | 6.50 / 9.02 s | 8.30 / 11.95 s |
| Upload (≈1.3 MB) p50 / p95 | 1.17 / 2.34 s | 4.77 / 8.62 s | 8.34 / 11.80 s |
| Job queue delay p50 / p95 | 13.0 / 22.0 s | 66.4 / 96.5 s | 108.6 / 177.2 s |
| Job execution p50 / p95 | 9.8 / 12.8 s | 14.5 / 20.2 s | 15.0 / 17.5 s |
| Job end to end p50 / p95 | 22.4 / 31.5 s | 84.4 / 108.8 s | 125.0 / 191.3 s |

What this shows:

- **No failed requests or jobs** at 10, 25 or 50 users. The earlier runs found and fixed a cross-project queue-number bug, and showed that a laptop going to sleep mid-run invalidates a level (the script now flags such levels).
- **This machine is saturated well before 50 users.** Throughput falls as users increase while latency rises, because API, runners, database, object store and the load generator share four cores. These numbers are not a capacity rating for a server.
- **Jobs are the bottleneck.** Each import, profile or connector load takes 10–15 s here, much of it starting a fresh isolated Python process on Windows. With 4 runners, the queue grows as soon as users start jobs faster than about one every 3–4 seconds. Add runners (on separate hosts) for job-heavy teams. Watch `axiom_job_queue_oldest_age_seconds`.
- **SQL runs inside the API process** (DuckDB, 2 threads and 1 GiB per query), so heavy SQL use competes with browsing on the same host.
- **Tuning seen in the logs:** the S3 client pool was raised from 10 to 32 connections after warnings at 50 users. Each API process keeps at most 10 database connections (5 + 5 overflow) for up to 40 concurrent requests; no request timed out waiting for one in these runs.
- **Linux:** CI runs a 5-user, 30-second smoke test with zero errors allowed on every push. No sustained Linux load test has been run.

Before relying on Axiom for a team, run the same script on the target hardware with the expected number of users and job mix.

## Checklist before a team deployment

- [ ] `deploy/nginx` installed per https-reverse-proxy.md: https-origin `AXIOM_PUBLIC_URL`, TLS 1.2+, HSTS, rate limits; `/api/v1/` and metrics return 404 from outside
- [ ] web server bound to `127.0.0.1` with `IPAddressDeny=any`; firewall opens only 80/443; ports 3000/8000 unreachable from another machine
- [ ] `AXIOM_ALLOW_LOOPBACK_HTTP` not set anywhere; `AXIOM_METRICS_TOKEN` differs from the service token
- [ ] proxy appends to `X-Forwarded-For`; `AXIOM_TRUSTED_PROXY_HOPS` set on the web server; brute-force protection on in the identity provider
- [ ] OIDC client registered per [oidc.md](oidc.md) (exact redirect and post-logout URIs, PKCE S256, standard flow only); `AXIOM_OIDC_ALLOWED_DOMAINS` and `AXIOM_ADMIN_EMAILS` set; `AXIOM_ADMIN_PROVISIONING` chosen; the checklist at the end of oidc.md passes against your provider
- [ ] leaver process: disable at the provider **and** `axiom-admin user-disable` (Axiom has no back-channel logout)
- [ ] projects created in local mode given an owner with `axiom-admin project-owner`
- [ ] PostgreSQL per [postgresql.md](postgresql.md): `hostssl`-only `pg_hba`, roles from `provision.sql`, API as app role and runners as worker role with `AXIOM_DATABASE_MIGRATIONS=external`, `axiom-admin database-check` exits 0, encrypted storage and encrypted database backups
- [ ] S3 bucket private, with server-side encryption (`AXIOM_S3_SSE`), versioning (`AXIOM_S3_VERSIONING=required`) and a lifecycle rule; `axiom-admin storage-check --other-bucket <another>` exits 0 ([object-storage.md](object-storage.md), ADR-024)
- [ ] API and runner S3 credentials cannot delete; `storage-delete-orphans` runs with a separate maintenance identity
- [ ] all keys in the table above generated with `axiom-admin keygen`, delivered from a secret manager (`_FILE`), and escrowed with `axiom-admin keys-escrow` for a recipient other than the backup recipient ([secrets.md](secrets.md), ADR-025)
- [ ] `axiom-admin secrets-check` exits 0 on every API and runner host; no `connector_key` or `artifact_signing_key` left in `AXIOM_HOME/secrets/`
- [ ] runners on Linux from `deploy/runner/axiom-runner@.service`, provisioned with `provision-pool.sh` (one OS user and `AXIOM_HOME` per pool), kernel 6.7+ or `AXIOM_JOB_NETWORK=host` with a host firewall ([runner.md](runner.md), ADR-026)
- [ ] `axiom-runner --check` passes inside each unit (the unit's `ExecStartPre`); the start-up log shows `enforcement=hard: cgroup v2`
- [ ] each pool's `IPAddressAllow=` lists only its database, object store and resolver; `169.254.0.0/16` is not reachable from pool users
- [ ] projects that must not see each other's data are in different pools
- [ ] JSON logs collected (API, runners, nginx `axiom_json`); every API host scraped with the token; the rules in `deploy/monitoring/` loaded and `scripts/check-monitoring.sh` passing; Alertmanager receivers mapped to the owners in [observability.md](../operations/observability.md); a test alert delivered
- [ ] scheduled `axiom-admin backup … --push` and `backup-prune --confirm` (`axiom-backup.timer`) with `AXIOM_BACKUP_ENCRYPTION=required`; `AXIOM_BACKUP_WORK_DIR` on an encrypted volume
- [ ] off-site bucket in another region or provider, versioned, with Object Lock (`AXIOM_BACKUP_S3_LOCK_MODE`/`_LOCK_DAYS`) and SSE; backup hosts use write-only credentials (`deploy/backup/aws/`); `axiom-admin backup-offsite-check` passes
- [ ] **a restore drill (`deploy/backup/restore-drill.sh`) succeeded on your own infrastructure**, its output kept with the date, and the measured times compared with your RTO; repeated monthly
- [ ] signing public key and the restore runbook ([backup-and-recovery.md](../operations/backup-and-recovery.md) §8) stored where they can be reached without production
- [ ] backup identity (private key) created offline, stored in two places, and never on a server
- [ ] audit signing key (`AXIOM_AUDIT_SIGNING_KEY`) created, held only on the checkpoint host in a root-only `/etc/axiom/audit.env`, its public key published as `AXIOM_AUDIT_TRUSTED_KEYS`
- [ ] audit bucket with Object Lock in COMPLIANCE mode, in an account the database administrators do not control (`deploy/audit/`); writer credentials only on the checkpoint host
- [ ] scheduled `axiom-admin audit-checkpoint` and `audit-verify --segments` (`axiom-audit-checkpoint.timer`, `axiom-audit-verify.timer`); the first `audit-verify` shows `checkpoints.external` equal to `checkpoints.database`; `AxiomBackupNeverSucceeded`, `AxiomAuditCheckpointNeverRun` and `AxiomAuditVerifyNeverRun` resolved after the first runs
- [ ] an audit export verified with `scripts/audit_verify_standalone.py` on a machine outside the deployment
- [ ] load test run on the target hardware with the expected number of users (`scripts/load_test.py`)
- [ ] open items in the multi-user threat model reviewed and each one closed or accepted in writing
