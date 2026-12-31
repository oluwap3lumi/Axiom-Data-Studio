# ADR-023: PostgreSQL hardening: TLS, least-privilege roles, migrations and pooling

- Status: accepted (2026-12-31)
- Builds on [ADR-014](ADR-014-server-storage-postgres-s3-backups.md) (PostgreSQL metadata), [ADR-013](ADR-013-server-mode-auth-rbac-audit.md) (RBAC and audit) and [ADR-015](ADR-015-worker-pools-job-sandbox.md) (project scope in jobs). Guide: [deployment/postgresql.md](../deployment/postgresql.md).

## Context

A review of the PostgreSQL support against the production hardening request found:

1. **TLS had two gaps.**
   - Connections to `localhost`, `127.0.0.1` or `::1` silently skipped verification.
   - Worse, the driver (pg8000 1.31) reads "no TLS context" as *prefer*: it tries TLS without checking the certificate, and continues in plaintext if the server declines. So the loopback exemption was opportunistic, unverified TLS, not a clear choice.
   - Remote hosts were already verify-full (TLS 1.2+, CA and host name), and URL options such as `sslmode=disable` were already refused.
2. **One role did everything.**
   - The API and the runner both ran migrations at start-up, so the role they connected with had to own every table.
   - Nothing refused a superuser or a role with administrative attributes.
   - The audit trail could be edited or deleted by the application's own role. The hash chain detects that, but does not prevent it.
   - Restore needed DDL rights through the same URL.
3. **Concurrent start-up migrations raced.** An API and a runner starting together could both try to create the same tables; one failed.
4. **Pooling was fixed:**
   - 5 + 5 connections per process, the same in every short-lived job process;
   - a 30 s socket timeout and no server-side statement timeout;
   - no pool timeout or recycle settings;
   - no way to tell Axiom's processes apart in `pg_stat_activity`.
5. **Errors:**
   - SQLAlchemy puts statement parameters into exception messages. Parameters can hold session-token hashes, e-mail addresses or row values, and they reached text-format logs.
   - A database outage answered 500 `internal_error`, with a server-side traceback; `/health` did the same.
6. **SQL injection and dynamic SQL** were reviewed and found sound:
   - All application queries go through the SQLAlchemy ORM or Core with bound parameters.
   - The raw SQL that exists interpolates only fixed table names from the metadata or integer constants (backup, engine set-up).
   - Job code cannot run `text()` at all (ADR-015 scope).
   - The SQL console and connectors use separate DuckDB contexts with validated identifiers (ADR-016).
   - Connectors already refused the metadata database's address.
7. **Extensions:** Axiom needs none, and nothing reported which extensions are installed.

## Decision

1. **Verified TLS everywhere.**
   - Every PostgreSQL connection uses TLS 1.2+ with certificate and host-name verification, against the system store or `AXIOM_DATABASE_CA_FILE`.
   - Plaintext is possible only to a loopback address and only with `AXIOM_DATABASE_ALLOW_LOOPBACK_PLAINTEXT=1` (local tests). Even then Axiom passes `ssl_context=False` explicitly, never the driver's *prefer* default.
   - A server that answers the TLS request with "no" gets no start-up message, user name or password.
   - URLs must name a host and a database and carry no query options (no Unix sockets, no `sslmode`).
2. **Three roles.**
   - `deploy/postgres/provision.sql` creates them: owner, app and worker. None is a superuser, or may create roles or databases, replicate or bypass row security.
   - The database is owned by the owner role. `PUBLIC` may not connect, and nobody else may create schemas or temporary tables.
   - The script refuses administrator role names and is idempotent. Passwords are set with psql's `\password`, which sends only a SCRAM hash.
3. **Grants come from code.**
   - `axiom_api.persistence.pg_roles.table_privileges()` classifies every table, derived from the job-scope classification (ADR-015).
   - **app:** SELECT, INSERT, UPDATE and DELETE on every table, except `audit_events` (SELECT and INSERT only) and `alembic_version` (SELECT).
   - **worker:** full DML on the tables jobs use; SELECT and UPDATE on `projects`; SELECT on `connector_secrets`; SELECT and INSERT on `artifact_signatures`; SELECT on `alembic_version`. Nothing on users, sessions, sign-in attempts, administrator grants, memberships, the audit trail or copilot tables.
   - `axiom-migrate` revokes and re-grants after every upgrade, so a removed privilege disappears too. A table without a rule cannot be added: a unit test fails, and a table found in the schema without a rule gets nothing.
4. **Separated migrations** (`AXIOM_DATABASE_MIGRATIONS=external`).
   - The API and runner never run DDL.
   - `axiom-migrate` runs it with the owner's `AXIOM_DATABASE_MIGRATION_URL`, which never needs to be in the API's or runner's environment. Restore also uses the owner, then re-grants.
   - The API and runner refuse to start on a schema that is not the current head. A role that has not been granted its privileges yet gets an explanation, not a permission error.
   - `startup` (the default, for compatibility and local use) keeps the single-role behaviour.
5. **Start-up role checks** in the API and runner, on PostgreSQL in every mode (`pg_roles.check_role`):
   - Refused: superuser, CREATEROLE, CREATEDB, REPLICATION, BYPASSRLS.
   - Refused: membership of a role with any of those attributes, of the server-file and program roles, `pg_read_all_data`, `pg_write_all_data`, `pg_signal_backend`, `pg_checkpoint`, `pg_maintain`, `pg_create_subscription`, `pg_use_reserved_connections`, or the managed-service administrator roles (`rds_superuser`, `azure_pg_admin`, `cloudsqlsuperuser`, `alloydbsuperuser`).
   - In `external` mode also refused: owning any object in the schema (directly or through membership), owning the schema or the database, or holding CREATE on either.
   - `axiom-migrate` applies the first two checks to the owner role.
   - `axiom-admin database-check` prints the same report, plus TLS in use, extensions, server version and schema revision, and exits 1 on any problem.
6. **Migration safety.**
   - Upgrades on PostgreSQL hold a session advisory lock, so concurrent migrators wait.
   - Each revision runs in its own transaction (transactional DDL), so a failed upgrade stays at the previous revision and can be re-run. A second run changes nothing.
   - `axiom-migrate --check` exits 1 when the schema is not current.
   - Downgrades are not supported; recovery is restore from backup (ADR-014/020).
   - Migrations that drop or rewrite data need their own ADR, a verified backup and an expand-then-contract sequence. None exists today: migrations `0001`–`0017` only add.
7. **Pooling and timeouts** are settings per process:
   - `AXIOM_DATABASE_POOL_SIZE` (5), `..._MAX_OVERFLOW` (5) and `..._POOL_TIMEOUT_S` (30, then 503);
   - `..._POOL_RECYCLE_S` (1800) and `pool_pre_ping`, so connections dropped by a server, a failover or a proxy are replaced;
   - `..._TIMEOUT_S` (30, connect and socket) and `..._STATEMENT_TIMEOUT_S` (25, which must be below the socket timeout so the server cancels first);
   - `..._IDLE_TRANSACTION_TIMEOUT_S` (0 = off), and a fixed 30 s `lock_timeout`.
   - Job processes use a pool of 1 + 1. Migrations use 1 + 1 with no statement timeout. Backup export and restore lift the statement timeout for their own transaction.
   - Each process sets `application_name` (`axiom-api`, `axiom-runner`, `axiom-job`, `axiom-admin`, `axiom-migrate`).
8. **Errors.**
   - Engines use `hide_parameters=True`.
   - Connection failures, pool exhaustion and the SQLSTATE classes 08, 53 and 57 (plus `55P03`, lock timeout) answer 503 `database_unavailable` with `Retry-After` and a fixed message.
   - The log records the exception type and SQLSTATE, never the driver message (which can name hosts and roles). `/health` answers the same way.
9. **Tenant isolation stays in the application, with the database as a backstop.**
   - Project membership is checked on every API request (ADR-013), and job code sees only its project (ADR-015).
   - The worker role now cannot read identities, sessions or the audit trail even if a job is compromised.
   - Connectors refuse both database addresses.
   - Row-level security is **not** used yet; see below for where it would be needed.

## Where row-level security would be needed

RLS adds protection only where someone *other than Axiom's own code* holds a database role. That is the case in three places:

| Situation | Today | What RLS would need |
| --- | --- | --- |
| A compromised job process (worker role) | can read and change the job tables of every project, including encrypted connector secrets; cannot see identities, sessions, memberships or the audit trail | a role per worker pool and policies on every project table: `project_id IN (SELECT id FROM projects WHERE worker_pool = <pool of current_user>)`, keyed on the role, which a job cannot change, never on a setting it could `SET` |
| Direct read access for analysts or BI tools | not supported; use exports | a separate read-only role with policies per project member, which duplicates ADR-013's RBAC in SQL |
| Different tenants sharing one database | not supported (one organisation per deployment) | per-tenant roles and policies on every table, or separate databases |

The pool-role design is the next step if pools with different trust levels share a database. It is recorded as an open item in the [multi-user threat model](../security/multi-user-threat-model.md). It was not done now for three reasons:

- it needs policies on about 30 tables, joins for the tables that reach their project through a parent, and a pool-to-role mapping that migrations keep in step;
- most deployments run one pool;
- a policy keyed on a session setting would be easy to write but gives no protection: the job holds the connection and can change the setting.

## Consequences

- **Breaking for deployments that connect as a superuser or administrator.** They no longer start; the error names the problem and the guide shows how to move.
- **Breaking for a loopback database without TLS.** It needs `AXIOM_DATABASE_ALLOW_LOOPBACK_PLAINTEXT=1`, or better, TLS.
- **Existing single-role deployments keep working.** They can move to separated roles without touching data: `provision.sql`, `transfer-ownership.sql` (ownership only, one transaction), then `axiom-migrate`. The move is tested with rows at an older revision.
- **The whole PostgreSQL test suite** (the `server-storage` CI job) now runs as the app role in `external` mode, so any code path that needs more than the app's privileges fails in CI.
- **Real-server tests.** A real TLS-only PostgreSQL (Docker, `test_postgres_hardening.py`) checks: certificate and host-name refusal; server-side plaintext refusal; 21 administrative statements refused for the app role; the worker's denied tables; the start-up refusals; an API and a process-isolated runner as separate roles; concurrent migrations; the existing-deployment migration path.
- **The load test** runs two APIs as the app role and two runners as the worker role.
- **Not changed:**
  - **Storage encryption at rest:** the database provider's job.
  - **Backups:** ADR-020 encrypts Axiom's archive; database-level backups (snapshots, WAL archives) must be encrypted by the provider.
  - **Secrets:** stored in the environment or a secret manager; Axiom has no IAM-token authentication.

## Alternatives considered

- **Keep loopback plaintext as the default:** rejected. "Production refuses unencrypted connections" must not depend on where the database happens to run, and the old default was in fact unverified opportunistic TLS.
- **`ALTER DEFAULT PRIVILEGES` instead of grants from code:** rejected. Every new table would automatically become readable by the worker, which is the mistake the classification exists to prevent.
- **A settings-based RLS policy (`SET axiom.project_id`):** rejected as security theatre for the reason above.
- **Making `external` the default:** rejected for now. Local mode and existing single-host deployments would stop starting. The guide and the server checklist require it for team deployments.
