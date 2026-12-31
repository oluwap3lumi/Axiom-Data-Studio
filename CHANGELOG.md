# Changelog

## Unreleased (P8, in development)

- **Job execution hardening (ADR-026).**
  - A seccomp-bpf filter on every thread of a job process: no new processes (fork bombs, `subprocess`), namespaces, `ptrace`, mounts, `bpf`, `io_uring`, keyrings or modules, and only IPv4/IPv6 sockets. x86_64 and aarch64.
  - Landlock is now applied while the job process has a single thread: before, the cancellation listener thread stayed unrestricted. `/etc` is granted entry by entry (certificates, name resolution, time zone, …) instead of whole. Job processes are not dumpable and write no core dumps.
  - Per-job limits beyond memory: tasks (`AXIOM_JOB_MAX_TASKS`, cgroup `pids.max`), CPU (`AXIOM_JOB_CPUS`, `cpu.max`) and staging disk (`AXIOM_JOB_DISK_MB`, checked every heartbeat; `RLIMIT_FSIZE` per file; `disk_limit_exceeded`). Usage records the limits, CPU time, throttling and task counts.
  - At most `AXIOM_MAX_JOBS_PER_PROJECT` running jobs per project in a pool (default: slots − 1, at least 1).
  - Server mode requires `AXIOM_JOB_ISOLATION=process`, `AXIOM_JOB_SANDBOX=required` and `AXIOM_JOB_CGROUP=required`. The runner refuses to start unless its host checks pass: not root, no capabilities, no host-control groups or container sockets, a private `AXIOM_HOME` claimed by its pool, Landlock with TCP rules (`AXIOM_JOB_NETWORK=landlock`, or `host` with a firewall), and delegated memory/pids/cpu controllers within the service's `MemoryMax`/`TasksMax`. `axiom-runner --check` prints the checks. A result whose job reports no sandbox is discarded.
  - The next runner removes the staging of a runner that died and sweeps its job cgroups; staging removal survives permissions a job removed.
  - `deploy/runner/`: systemd unit per pool, provisioning script, environment examples and an nftables egress example. Guide: `docs/deployment/runner.md`. CI runs the unit under systemd with a real job.
  - **Breaking:** server mode refuses unsandboxed or unlimited jobs (`AXIOM_ALLOW_UNSANDBOXED_JOBS=1` for test suites only); `AXIOM_JOB_CGROUP=required` also needs the pids and cpu controllers; jobs cannot start processes. No migration; no new dependency.
- **Secrets and key lifecycle (ADR-025).**
  - Every secret setting also accepts `NAME_FILE`, the path of a file holding it. That works with systemd credentials, Docker and Kubernetes secrets, Vault Agent and the cloud secret-store CSI drivers. The file must be absolute, regular and not writable by others. The web server's `AXIOM_SERVICE_TOKEN_FILE` and the copilot's `ANTHROPIC_API_KEY_FILE` work the same way.
  - Server mode requires `AXIOM_SECRETS_KEY` and `AXIOM_SIGNING_KEY` (no keys generated next to the data), and refuses secrets marked as test or placeholder values. In every mode, malformed keys stop start-up.
  - Connector-key rotation without data loss: `AXIOM_SECRETS_PREVIOUS_KEYS` (decrypt only), then `axiom-admin secrets-rekey --confirm`.
  - Signing-key revocation: `AXIOM_SIGNING_REVOKED_KEYS` overrides trust. `axiom-admin signatures-resign` re-hashes each artifact before re-signing it.
  - Key escrow separate from data backups: `axiom-admin keys-escrow` / `keys-recover`, for `AXIOM_KEY_ESCROW_RECIPIENT`, which must differ from the backup recipient.
  - `axiom-admin keygen secrets|signing` and `axiom-admin secrets-check` (sources, key ids, stored items per key, problems; never values).
  - Key files: owner-only, refused if others can read them or if they are symbolic links (POSIX); never created inside the workspace by `keygen`/`backup-keygen`/escrow.
  - Configured secret values are masked in every log line and traceback.
  - Guide with inventory, migration, rotation runbook and compromise response: `docs/deployment/secrets.md`. No encryption or signature format changed.
  - **Breaking:** server mode needs `AXIOM_SECRETS_KEY` and `AXIOM_SIGNING_KEY` (move existing workspace keys as in the guide, §3); test-marked secrets are refused in server mode; key files readable by others are refused. No migration; no new dependency.
- **Object storage hardening (ADR-024).**
  - The API and runner check the bucket at start-up. They refuse to start if anonymous requests can list or read it, or if it has public ACL grants or a public policy. Whatever the provider cannot report (public access block, ownership controls, default encryption) is shown as unverified: a warning with `AXIOM_S3_CHECKS=auto`, refused with `strict`. `axiom-admin storage-check [--other-bucket NAME]` prints every check and confirms the credentials are refused by other buckets.
  - `AXIOM_S3_SSE` is required in server mode (`AES256`, `aws:kms` or `none`). With a KMS key ARN, every upload must confirm that key. Content stored before encryption was configured is uploaded again, encrypted, when it is reused.
  - `AXIOM_S3_VERSIONING=required` refuses to start unless bucket versioning is enabled.
  - `axiom-admin storage-orphans` and `storage-delete-orphans [--older-than-days N] [--confirm]` (a dry run without `--confirm`; audited). Only unreferenced objects older than `AXIOM_S3_ORPHAN_GRACE_DAYS` (30) are deleted, and each is re-checked just before. On a versioned bucket a delete is undone if the content became referenced or was uploaded again meanwhile. Reused content older than half the grace period is uploaded again, so live content never looks old.
  - The AWS SDK's loggers are held at WARNING (at DEBUG they print signed URLs). No presigned URLs are issued, and a test enforces that. Content over 5 GiB is refused before upload (`object_too_large`).
  - Example AWS bucket policy, IAM (app without delete; maintenance), lifecycle, public access block and default encryption, plus MinIO policies, in `deploy/s3/`. Guide: `docs/deployment/object-storage.md`.
  - **Breaking:** server mode with `AXIOM_S3_BUCKET` needs `AXIOM_S3_SSE`. An http endpoint on loopback needs `AXIOM_S3_ALLOW_LOOPBACK_HTTP=1` (tests only). A publicly readable bucket stops start-up. No migration; no new dependency.
- **PostgreSQL hardening (ADR-023).**
  - Every PostgreSQL connection is verified TLS 1.2+ (certificate and host name), loopback included. A database on this computer without TLS needs `AXIOM_DATABASE_ALLOW_LOOPBACK_PLAINTEXT=1` (tests only). Previously the loopback exemption fell back to the driver's unverified "prefer" mode.
  - Three least-privilege roles from `deploy/postgres/provision.sql`: owner (migrations), app (API) and worker (runner). `axiom-migrate` grants the app and worker roles exactly their table privileges after every upgrade (`AXIOM_DATABASE_APP_ROLE`, `AXIOM_DATABASE_WORKER_ROLE`). The app role may only add and read audit events. The worker role cannot see users, sessions, memberships, the audit trail or copilot data.
  - `AXIOM_DATABASE_MIGRATIONS=external`: the API and runner never change the schema, and refuse to start on an outdated one or with a role that owns tables. `axiom-migrate` (with `AXIOM_DATABASE_MIGRATION_URL`) migrates under an advisory lock; `axiom-migrate --check` reports whether a migration is due. Restore uses the migration URL and re-grants.
  - The API and runner refuse superusers, roles that may create roles or databases, replicate or bypass row security, and members of administrative, server-file or all-data roles. `axiom-admin database-check` reports a role's attributes, TLS, extensions and schema revision.
  - Pool and timeout settings: `AXIOM_DATABASE_POOL_SIZE`, `..._MAX_OVERFLOW`, `..._POOL_TIMEOUT_S`, `..._POOL_RECYCLE_S`, `..._TIMEOUT_S`, `..._STATEMENT_TIMEOUT_S` (25 s) and `..._IDLE_TRANSACTION_TIMEOUT_S`. Each process names itself in `pg_stat_activity`.
  - Database outages, pool exhaustion and timeouts answer `503 database_unavailable` with `Retry-After`, including `/health`. Statement parameters never appear in error messages or logs.
  - `deploy/postgres/transfer-ownership.sql` moves an existing single-role deployment's tables to the owner role without touching data. Guide: `docs/deployment/postgresql.md`.
  - **Breaking:** connecting as a superuser or administrative role now stops start-up, and so does a loopback database without TLS (unless the test switch is set). No schema migration; no new dependency.
- **Sign-in hardening (ADR-022).**
  - Administrators now need a grant bound to their account, as well as a verified address on `AXIOM_ADMIN_EMAILS`. A second account showing the same address is never an administrator. `AXIOM_ADMIN_PROVISIONING=sign_in` (default) or `cli`.
  - New `axiom-admin` commands: `users`, `admins`, `user-disable` (ends all sessions), `user-enable`, `sessions-revoke`, `admin-grant`, `admin-revoke`, and `project-owner` (only for projects with no owner, e.g. made in local mode).
  - Signing in ends the browser's previous session. Sign-out can end every session (`everywhere`) and then sends the browser to the provider's sign-out page (`AXIOM_OIDC_PROVIDER_LOGOUT`).
  - Member invitations refuse addresses shared by several accounts, and removing an allowed domain ends its sessions.
  - Stricter token checks: https endpoints, no `kid` only with one key, issue time within 10 minutes, bounded claims.
  - More audit events: `account_created`, `admin_grant` and operator commands, with no tokens or claims.
  - Database migration `0017`. **Upgrade note:** existing administrators regain their rights at their next sign-in (or through `admin-grant`). Register `https://<host>/sign-in?signed_out=1` as a post-logout redirect URI at the provider.
  - Guide: `docs/deployment/oidc.md`.
- **HTTPS and reverse proxy (ADR-021).**
  - A production nginx configuration in `deploy/nginx/`, run for real in CI. It covers TLS 1.2/1.3, an http→https redirect, HSTS and security headers, forwarding headers replaced rather than trusted, `/api/v1/` and metrics blocked, and limits on body size, timeouts and request rate. Guide: `docs/deployment/https-reverse-proxy.md`.
  - The web server now refuses requests that did not arrive over https at the public host: GET/HEAD are redirected (`308`) and other methods get `403 https_required`. It sends HSTS (`AXIOM_HSTS_MAX_AGE`, `AXIOM_HSTS_INCLUDE_SUBDOMAINS`, `AXIOM_HSTS_PRELOAD`). The BFF never proxies the metrics endpoint.
  - The API ignores `X-Forwarded-*`, and refuses to start if the metrics token equals the service token.
  - **Breaking:** in server mode, `AXIOM_PUBLIC_URL` must be an `https://` origin (no path, query or credentials) in both the API and the web server. `http://127.0.0.1` now needs `AXIOM_ALLOW_LOOPBACK_HTTP=1` (testing only), and an https address needs `AXIOM_TRUSTED_PROXY_HOPS` ≥ 1 on the web server.
  - No migration or new dependency.
- **Encrypted backups (ADR-020).** `axiom-admin backup-keygen` creates an X25519 key pair. With `AXIOM_BACKUP_RECIPIENT` set, `axiom-admin backup` encrypts the signed archive for that public key, so backup hosts never hold the private key. `AXIOM_BACKUP_ENCRYPTION=required` refuses to write unencrypted backups. `verify` and `restore` take `--identity` (or `AXIOM_BACKUP_IDENTITY_FILE`). The format is AES-256-GCM in authenticated 64 KiB chunks, with a key from X25519 and HKDF-SHA256 that is new for every file; damaged, truncated or reordered files are refused. Unencrypted archives still verify and restore. No new dependency (`cryptography` is already used).
- **Rate limits and sign-in lock-out (ADR-019).** In server mode, each signed-in user has a budget for reads and for writes (`429` with `Retry-After`). Each client address has a sign-in budget and is locked out for 15 minutes after 10 failed sign-ins. The web server passes the client address taken from `X-Forwarded-For` (`AXIOM_TRUSTED_PROXY_HOPS`). New settings `AXIOM_RATE_LIMIT`, `AXIOM_RATE_LIMIT_READS_PER_MINUTE`, `..._WRITES_PER_MINUTE`, `..._SIGNIN_PER_MINUTE`, `AXIOM_SIGNIN_LOCKOUT_FAILURES` and `AXIOM_SIGNIN_LOCKOUT_MINUTES`. Metrics `axiom_rate_limited_total` and `axiom_signin_lockouts_total`. Local mode is unchanged. No migration or new dependency.
- **Linux job memory limits that measure memory (ADR-018).** On Linux, `RLIMIT_AS` limited reserved address space, which native libraries grow with the number of CPU cores. On an 8-core machine a job using 0.3 GB reserved 4 GB, so jobs failed on larger machines (Linux CI started failing when the repository moved to them). Each job now runs in its own cgroup v2 with `memory.max` when the runner has a delegated cgroup (`Delegate=memory` in systemd, or `AXIOM_JOB_CGROUP_ROOT`). New settings `AXIOM_JOB_CGROUP` (`auto`, `required`, `off`) and `AXIOM_JOB_CGROUP_ROOT`. Job processes also start with native thread pools capped at `AXIOM_DUCKDB_THREADS` and `MALLOC_ARENA_MAX=2`. No migration or new dependency.
- **Fix: creating documents from a large dataset stopped the app.** Turning 3,000 rows into documents held the local database's write lock for longer than the 5-second wait limit, and the runner exited when its routine stale-job check could not get the lock. Text files are now written before the write transaction, which only adds the records. The runner logs a failed check and tries again on the next round.
- **Server mode, first part (not yet for internet deployment):** sign-in through an OpenID Connect provider, project roles (viewer, editor, owner), private copilot conversations, and an audit log with a hash chain (`axiom-admin audit-verify`). Local mode is unchanged. See ADR-013 and `docs/security/multi-user-threat-model.md`.
- **Shared storage for server deployments:** metadata in PostgreSQL (`AXIOM_DATABASE_URL`, TLS required off this computer) and artifact content in S3-compatible object storage (`AXIOM_S3_*`, checked on every download, optional server-side encryption). Backups work the same on both setups, and a local workspace moves onto server storage by backing up and restoring. Database migration `0013` adds an explicit job queue order. See ADR-014.
- **Job isolation between projects:**
  - Job code sees only its own project's records and artifact files.
  - On Linux, job processes run in a Landlock sandbox (files, programs, network ports). On Windows, jobs can't start other processes.
  - Settings: `AXIOM_JOB_SANDBOX` (`auto`, `required` or `off`).
  - Worker pools: runners started with `AXIOM_WORKER_POOL` take only their pool's jobs; `axiom-admin pools` lists them and `axiom-admin set-pool` moves a project.
  - Database migration `0014`. See ADR-015.
- **Read-only database and API connections** (Connections page):
  - Load PostgreSQL and SQL Server tables or JSON REST APIs into datasets. Each load makes a new version; a load with no changes makes none.
  - Full or incremental loads (by a watermark column, merged by key). Incremental loads do not see deleted rows.
  - Column changes are reported; removed or retyped columns fail the load.
  - Passwords and tokens are stored encrypted (`AXIOM_SECRETS_KEY` or a key file) and never shown again. Only project owners add secrets and connections.
  - Outbound address checks: server mode refuses private, loopback and cloud-metadata addresses unless `AXIOM_CONNECTOR_ALLOWED_HOSTS` lists them; Axiom's own services are always refused. REST redirects are never followed.
  - Health checks per connection. New dependencies: python-tds (MIT), pyOpenSSL (Apache-2.0).
  - Database migration `0015`. See ADR-016.
- **Monitoring and signed outputs:**
  - JSON log lines with request, job and run ids (`AXIOM_LOG_FORMAT`, `AXIOM_LOG_LEVEL`). They never contain data values, SQL, tokens or exception messages.
  - `GET /api/v1/ready` (readiness checks).
  - `GET /api/v1/metrics` (Prometheus text, only with `AXIOM_METRICS_TOKEN`).
  - Report renders, workflow export zips and backups are signed with an Ed25519 deployment key (`AXIOM_SIGNING_KEY` or a key file; `AXIOM_SIGNING_TRUSTED_KEYS` for rotation).
    - Check them with `axiom-admin verify` and `axiom-admin signing-key`, or with `GET /api/v1/signing-key`, `/artifacts/{id}/signature` and `/artifacts/{id}/verification`. The report-render check now includes signatures.
    - Backups with an invalid signature are refused.
  - Database migration `0016`. No new dependencies. See ADR-017.
- **Load test and deployment review:**
  - `scripts/load_test.py` simulates signed-in users against real API and runner processes on PostgreSQL + S3. A 5-user smoke run is in CI.
  - `docs/deployment/server-review.md` covers the proxy, processes, keys, monitoring, upgrades, measured load and a checklist.
- **Fixed:** a job that queued a follow-up job (import → profile) could reuse another project's queue number and fail when several projects imported at once.

## 0.1.0 (unreleased)

First packaged version, for a single user on one computer.

- **Data:** import CSV, XLSX and Parquet into immutable snapshots; profiles, quality checks and exports.
- **Workflows and SQL:** visual pipelines with saved revisions, lineage and caching; a read-only SQL workspace.
- **Statistics:** descriptive, diagnostic and inferential methods with assumptions, effect sizes and intervals.
- **Models:** regression, classification, clustering and forecasting with held-out evaluation.
- **Causal, mechanistic and qualitative analysis.**
- **Decision Lab:** linear and integer optimisation, scenarios, uncertainty and decision briefs.
- **Export:** runnable Python, notebook and SQL from a workflow; import into another workspace.
- **Reports and schedules:** reports that trace every number to its source; schedules that run while Axiom is running.
- **AI copilot:** optional and off by default.
- **Command line, backup and restore.**

Known limits are listed in the documents under `docs/methods/`.
