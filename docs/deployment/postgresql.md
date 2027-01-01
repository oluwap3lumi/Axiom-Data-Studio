# PostgreSQL for a team deployment: hardening guide (ADR-023)

This guide sets up PostgreSQL as Axiom's metadata database with encrypted connections, three least-privilege roles, separated migrations and bounded connection pools. Decisions and reasons: [ADR-023](../adr/ADR-023-postgresql-hardening.md). Artifact *content* lives in object storage ([ADR-014](../adr/ADR-014-server-storage-postgres-s3-backups.md)); PostgreSQL holds metadata only.

Tested with PostgreSQL 18.7 in Docker. The scripts need psql 15 or later. Nothing here assumes a particular provider; provider notes are marked as such and were **not** tested against the provider.

## 1. What Axiom expects

| | |
| --- | --- |
| Connections | TLS 1.2+ with certificate and host-name verification (verify-full). Axiom refuses anything else. |
| Roles | **owner** (migrations, owns the tables), **app** (the API), **worker** (runners and their jobs). None is a superuser or administrator; Axiom refuses to start otherwise. |
| Extensions | None. Do not install any into Axiom's database. |
| Schema | One schema (`axiom` for new deployments; existing ones may stay in `public`). |
| Migrations | Run by `axiom-migrate` as the owner. The API and runner never change the schema (`AXIOM_DATABASE_MIGRATIONS=external`). |

What each role may do (granted by `axiom-migrate`; the rules are in `axiom_api/persistence/pg_roles.py`):

| Tables | app | worker |
| --- | --- | --- |
| project data (datasets, runs, jobs, artifacts, workflows, reports, models, decisions, qualitative, schedules, connections, …) | read, insert, update, delete | read, insert, update, delete |
| `projects` | read, insert, update, delete | read, update |
| `connector_secrets` (encrypted) | read, insert, update, delete | read |
| `artifact_signatures` | read, insert, update, delete | read, insert |
| `audit_events`, `audit_checkpoints` | **read, insert only** (triggers also refuse update, delete and truncate by the owner, ADR-029) | none |
| users, sessions, sign-in attempts, administrator grants, project members, copilot | read, insert, update, delete | none |
| `alembic_version` | read | read |
| create, alter or drop anything; roles; databases; extensions; server files | none | none |

## 2. Prepare the server

On a self-managed server, in `postgresql.conf`:

```ini
listen_addresses = '10.20.0.5'          # a private address, never 0.0.0.0 on a public network
ssl = on
ssl_cert_file = '/etc/postgresql/tls/server.crt'   # certificate for the name in AXIOM_DATABASE_URL
ssl_key_file  = '/etc/postgresql/tls/server.key'   # owned by postgres, mode 0600
ssl_min_protocol_version = 'TLSv1.2'
password_encryption = 'scram-sha-256'
max_connections = 200                   # see section 6
log_connections = on
log_disconnections = on
```

In `pg_hba.conf`, allow only TLS with SCRAM, only from the hosts that run Axiom, only to Axiom's database. Have no `host` (plaintext) line for it at all:

```text
# TYPE   DATABASE  USER                                  ADDRESS         METHOD
hostssl  axiom     axiom_app,axiom_worker,axiom_owner    10.20.0.0/24    scram-sha-256
```

`hostssl` makes the **server** refuse plaintext as well, so a misconfigured client cannot fall back. The test suite runs a server configured exactly like this (`tests/integration/test_postgres_hardening.py`).

**Managed services (not tested):**

- AWS RDS / Aurora: set `rds.force_ssl=1` and use the RDS CA bundle as `AXIOM_DATABASE_CA_FILE`.
- Azure Database for PostgreSQL: `require_secure_transport=ON` (the default); the server's CA chains to a public root, so the system store usually suffices.
- Google Cloud SQL: "Allow only SSL connections"; use the instance's server CA file.

Never give Axiom the service's administrator account. Run the script below *as* that administrator to create Axiom's own roles.

## 3. Create the roles, database and schema

From an administrator's psql session over TLS:

```bash
psql "host=db.example.org dbname=postgres user=dbadmin sslmode=verify-full sslrootcert=/etc/axiom/db-ca.pem" \
     -v db=axiom -v schema=axiom -f deploy/postgres/provision.sql
```

The script is idempotent and never drops or rewrites data. It:

- creates the three roles with no administrative attributes and a connection limit each;
- creates the database owned by `axiom_owner`, revokes `PUBLIC`'s rights on it, and lets only the three roles connect;
- creates the schema owned by `axiom_owner`, gives app and worker `USAGE` only, and sets each role's `search_path` in that database.

It refuses names that belong to a superuser or administrator, duplicate names, and names that are not lower-case identifiers. Options: `-v owner=… -v app=… -v worker=…`, `-v owner_connections=5 -v app_connections=60 -v worker_connections=60`.

Then set the passwords from the same psql session. `\password` prompts and sends only a SCRAM hash; never write passwords into the script, a command line or shell history:

```text
\password axiom_owner
\password axiom_app
\password axiom_worker
```

Store each password in your secret manager. The owner's password goes **only** to the place where you run migrations.

## 4. Configure Axiom

One environment file per kind of process. Files are root-owned, `0600`.

`/etc/axiom/migrate.env` (deploy pipeline or an operator's shell only):

```ini
AXIOM_DATABASE_URL=postgresql://axiom_app:<secret>@db.example.org:5432/axiom
AXIOM_DATABASE_MIGRATION_URL=postgresql://axiom_owner:<secret>@db.example.org:5432/axiom
AXIOM_DATABASE_CA_FILE=/etc/axiom/db-ca.pem
AXIOM_DATABASE_MIGRATIONS=external
AXIOM_DATABASE_APP_ROLE=axiom_app
AXIOM_DATABASE_WORKER_ROLE=axiom_worker
```

`/etc/axiom/api.env`:

```ini
AXIOM_DATABASE_URL=postgresql://axiom_app:<secret>@db.example.org:5432/axiom
AXIOM_DATABASE_CA_FILE=/etc/axiom/db-ca.pem
AXIOM_DATABASE_MIGRATIONS=external
```

`/etc/axiom/runner.env`:

```ini
AXIOM_DATABASE_URL=postgresql://axiom_worker:<secret>@db.example.org:5432/axiom
AXIOM_DATABASE_CA_FILE=/etc/axiom/db-ca.pem
AXIOM_DATABASE_MIGRATIONS=external
```

Rules for every URL:

- **Host:** it must name a host whose certificate covers that name (or IP). Unix sockets are not supported.
- **Query options:** none (`?sslmode=…` and similar are refused). TLS is configured by Axiom, not by the URL.
- **CA file:** `AXIOM_DATABASE_CA_FILE` is for a private CA. Without it, the operating system's trust store is used.

Run the API and runner commands that need the database as their own users. `axiom-admin backup`, `audit-verify`, `users` and the other admin commands use `AXIOM_DATABASE_URL`, so run them with `api.env`. `axiom-admin restore` uses the migration URL when set.

## 5. Create the schema and check it

```bash
set -a; . /etc/axiom/migrate.env; set +a
axiom-migrate               # creates the tables, then grants app and worker their privileges
axiom-migrate --check       # exit 0: the schema is current
axiom-admin database-check  # the app role: attributes, TLS, extensions, schema; exit 1 on a problem
axiom-admin database-check --migration-role
```

`database-check` prints JSON with no passwords or addresses:

- the role's attributes and administrative memberships;
- what it owns and whether it may create objects;
- whether this connection uses TLS and which version;
- installed extensions (expect only `plpgsql`);
- the server version and the schema revision;
- a `problems` list.

Run it after every change to roles or grants.

Start the API and runners. At start-up each process checks its own role and refuses to run if:

- it is a superuser, may create roles or databases, replicate or bypass row security;
- it belongs to an administrative role, the server-file roles or `pg_read_all_data` / `pg_write_all_data`;
- in `external` mode, it owns any table, the schema or the database, or may create objects in them;
- in `external` mode, the schema is not at this version's revision.

The error says which and how to fix it.

## 6. Connections, pools and timeouts

Each API or runner process keeps its own pool:

| Setting | Default | Meaning |
| --- | --- | --- |
| `AXIOM_DATABASE_POOL_SIZE` | 5 | connections kept open |
| `AXIOM_DATABASE_MAX_OVERFLOW` | 5 | extra connections under load (closed again afterwards) |
| `AXIOM_DATABASE_POOL_TIMEOUT_S` | 30 | wait for a free connection, then answer 503 `database_unavailable` |
| `AXIOM_DATABASE_POOL_RECYCLE_S` | 1800 | replace connections older than this (failovers, proxies that cut idle connections) |
| `AXIOM_DATABASE_TIMEOUT_S` | 30 | connect and socket timeout |
| `AXIOM_DATABASE_STATEMENT_TIMEOUT_S` | 25 | server cancels a statement after this; must be below the socket timeout; 0 = off |
| `AXIOM_DATABASE_IDLE_TRANSACTION_TIMEOUT_S` | 0 (off) | server ends sessions idle inside a transaction; see below |

Fixed behaviour:

- **Recovery.** Connections are tested before use (`pool_pre_ping`), so ones the server closed are replaced, not handed out.
- **Lock waits.** Write transactions wait at most 30 s for the write lock.
- **Job processes** use a pool of 1 + 1.
- **Migrations** run without a statement timeout.
- **Process names.** Every connection carries an `application_name` (`axiom-api`, `axiom-runner`, `axiom-job`, `axiom-admin`, `axiom-migrate`), visible in `pg_stat_activity`.

**Sizing `max_connections`.** At most (pool size + overflow) connections per API process and per runner process. Add 2 for each job running at the same time (`AXIOM_MAX_CONCURRENT_JOBS` per runner), 2 for a migration and some for administrators. Example: 2 API hosts and 2 runners with 2 concurrent jobs each gives 2 × 10 + 2 × 10 + 4 × 2 + 2 = 50. Keep the roles' connection limits from section 3 above what that formula gives, and `max_connections` above the sum.

**Connection poolers (PgBouncer and similar).** Use *session* pooling if you put one in between. Axiom sets session parameters when it connects (time zone, timeouts), and migrations use a session-level advisory lock; *transaction* pooling would mix those between clients. Run `axiom-migrate` directly against PostgreSQL, not through the pooler. Pooler TLS must also be verify-full to Axiom's client, and the pooler-to-server leg must be TLS too; `database-check` reports TLS on the leg it can see.

**`AXIOM_DATABASE_IDLE_TRANSACTION_TIMEOUT_S`.** Some requests read metadata and then compute for a while before their transaction ends, so a short value would cut working requests. If you set it, use at least the longest expected request (minutes, not seconds), and watch for `database_unavailable` answers.

## 7. Failures, health checks and logs

- **When the database cannot be reached** (connection refused, authentication or TLS failure, pool exhausted, too many connections, server shutting down, statement or lock timeout):
  - every API request and `/api/v1/health` answer **503** `database_unavailable`, with `Retry-After: 5` and the fixed message "The metadata database is unavailable";
  - the log records `database unavailable` with the exception type and SQLSTATE only. It never records the driver's message (which can name hosts and roles), and never statement parameters (engines run with `hide_parameters`).
- **`/api/v1/ready`** reports `database` and `schema` as booleans. Probe both on the API's loopback address, never through the public proxy.
- **Start-up failures** (role checks, schema not current) are printed by the process with the reason and no password. `axiom-admin database-check` prints the underlying error for the operator at that terminal.

## 8. Upgrades and migrations

Migrations live in `apps/api/src/axiom_api/persistence/migrations/versions/` and are numbered and linear (`0001_core` … `0019_audit_checkpoints`). `0019` adds the `audit_checkpoints` table and the append-only triggers; it changes no existing rows.

- **Versioned:** each revision is applied once and recorded in `alembic_version`. `axiom-migrate --check` tells a pipeline whether one is due.
- **Repeatable:** running `axiom-migrate` again on a current schema changes nothing except re-applying grants (idempotent). Concurrent runs wait for each other (advisory lock); tested with three at once.
- **Recoverable:** each revision runs in its own transaction, so a failure leaves the schema at the previous revision with nothing half-applied, and the command can be re-run after fixing the cause. Downgrades are not supported: to go back, restore the backup taken before the upgrade.
- **Non-destructive:** every migration so far only adds tables, columns and indexes. A future migration that drops or rewrites data needs its own ADR, a verified backup and an expand-then-contract sequence (add, deploy code that writes both, backfill, then remove in a later release).

Procedure:

1. `axiom-admin backup` (with `AXIOM_BACKUP_ENCRYPTION=required`), then `axiom-admin verify --require-signature` the archive.
2. Stop the runners (queued jobs wait), install the new version everywhere.
3. With `migrate.env`: `axiom-migrate`, then `axiom-migrate --check` and `axiom-admin database-check`.
4. Start the API hosts, check `/api/v1/ready` shows `schema: true`, then start the runners.

An API or runner of the new version that starts before step 3 refuses to run ("schema is at revision …; run axiom-migrate"). It changes nothing. The previous version keeps running until you stop it.

Restore (`axiom-admin restore`) creates the schema with the migration URL and re-applies the grants. It refuses a database that already has tables, refuses archives not signed by a trusted key, and checks the restored database and objects before reporting success. Full runbook: [backup-and-recovery.md](../operations/backup-and-recovery.md) §8.

## 9. Moving an existing deployment to separated roles

Deployments from before ADR-023 connected with one role, which created and owns the tables (usually in `public`), and migrated at start-up. To separate the roles without touching any data:

1. **Back up and verify** (as in section 8), then **stop the API and runners** until step 6. The script below revokes `PUBLIC`'s rights on the schema, which the old role may have relied on.
2. **Provision** the three roles into the existing database and schema. Choose role names different from the current one; the script will not change an existing database's owner or schema:

   ```bash
   psql "…dbname=postgres user=dbadmin…" -v db=axiom -v schema=public -f deploy/postgres/provision.sql
   ```

3. **Set the three passwords** with `\password`.
4. **Move ownership** of the tables from the old role to the owner. Only ownership changes, in one transaction:

   ```bash
   psql "…dbname=axiom user=dbadmin…" -v schema=public -v from_role=axiom -v owner=axiom_owner \
        -f deploy/postgres/transfer-ownership.sql
   ```

5. **Migrate and grant:** `axiom-migrate` with `migrate.env`. This also brings an older schema up to date.
6. **Switch the processes** to the new roles: `api.env` and `runner.env` with `AXIOM_DATABASE_MIGRATIONS=external`. Run `axiom-admin database-check`.
7. **Retire the old role** once nothing uses it. Revoke its `CONNECT` on the database, or `DROP OWNED BY` and `DROP ROLE` it after checking it owns nothing else.

This exact path is a test: a database one revision behind, with rows, owned by a single role, is moved and upgraded; every row is compared before and after (`test_single_role_deployment_moves_to_separated_roles_keeping_its_data`).

If the old role was a **superuser** (for example `postgres`), Axiom now refuses it. Follow the same steps with `-v from_role=postgres`; the tables then move to `axiom_owner`.

## 10. Encryption at rest and backups (operator requirements)

Axiom cannot see or enforce how the database stores data. For a team deployment:

- **Storage encryption:**
  - managed services: enable encryption at rest, the default on the major providers, ideally with a customer-managed key;
  - self-managed: put the data directory, WAL and temporary tablespaces on encrypted volumes (LUKS, BitLocker, cloud disk encryption).
- **Database backups and replicas:**
  - provider snapshots, `pg_basebackup` copies and WAL archives contain everything Axiom stores, including encrypted connector secrets and hashed session tokens;
  - encrypt them (provider-managed keys, or `pgBackRest` / `WAL-G` encryption), restrict who may restore them, and keep them apart from Axiom's `AXIOM_SECRETS_KEY`;
  - replicas need the same TLS and `pg_hba` rules as the primary.
- **Axiom's own backups** (`axiom-admin backup`) are encrypted for an offline key with `AXIOM_BACKUP_ENCRYPTION=required` ([ADR-020](../adr/ADR-020-encrypted-backups.md)). Test a restore regularly with `deploy/backup/restore-drill.sh` ([backup-and-recovery.md](../operations/backup-and-recovery.md) §9).
- **Logs:** Axiom sends values as bound parameters, so statement *text* in the server log holds no data. PostgreSQL does log the parameters themselves next to logged statements by default (`log_parameter_max_length = -1`). If you log statements (`log_statement`, `log_min_duration_statement`), set `log_parameter_max_length = 0`, and keep `log_parameter_max_length_on_error = 0` (the default).

## 11. Extensions, permissions and SQL

- **Extensions:** Axiom uses none. The app and worker roles cannot `CREATE EXTENSION` (tested). Keep the database free of extensions, especially ones that read files or open network connections (`dblink`, `postgres_fdw`, `file_fdw`, `adminpack`). `database-check` lists what is installed.
- **Default privileges:**
  - `provision.sql` revokes `PUBLIC`'s rights on the database and Axiom's schema, and removes `CREATE` on `public` for everyone but its owner;
  - `axiom-migrate` revokes everything on every table from `PUBLIC`.
  - Do not grant Axiom's roles membership in other roles.
- **SQL injection:** application queries are parameterised through SQLAlchemy. Raw SQL appears only with fixed table names or integer constants, and role and schema names in grants are validated and quoted. Job code cannot run raw SQL. Users' SQL runs in DuckDB on snapshots (the read-only SQL console) or against *their* sources (connectors), never against this database: connectors refuse its address.

## 12. Tenant isolation and row-level security

- **Within Axiom, the tenant is the project:**
  - the API checks membership on every request (ADR-013);
  - job code sees only its own project's rows (ADR-015);
  - the worker role cannot read identities, sessions, memberships or the audit trail at all.
- **Row-level security is not used.** It would add protection only where something other than Axiom's code holds a database role:
  - a compromised job: the remaining gap is the job tables of other projects;
  - direct analyst access: not supported; use exports;
  - several organisations in one database: not supported.
- **The design for per-pool roles with policies keyed on the role** is in [ADR-023](../adr/ADR-023-postgresql-hardening.md#where-row-level-security-would-be-needed). Until it exists:
  - do not give anyone else credentials to this database;
  - run pools with different trust levels against separate deployments.

## 13. Rollback

- **Configuration changes** (roles, TLS, pools): put back the previous environment files and restart. Grants added by `axiom-migrate` do no harm to an older version.
- **A failed migration:** the schema stays at the previous revision. Fix the cause, re-run `axiom-migrate`, or restore the backup.
- **A completed upgrade you want to undo:** restore the pre-upgrade backup into an empty database (`axiom-admin restore`), then point the previous version at it. Downgrade migrations are not supported.
- **Separated roles you want to undo:** keep using the owner role for everything with `AXIOM_DATABASE_MIGRATIONS=startup` (a non-superuser owner passes the start-up checks). Ownership can be moved back with `transfer-ownership.sql`.

## 14. Checklist

- [ ] Server: `ssl = on`, `ssl_min_protocol_version = 'TLSv1.2'`, `password_encryption = 'scram-sha-256'`, private `listen_addresses`
- [ ] `pg_hba.conf`: only `hostssl … scram-sha-256` lines for Axiom's database, limited to Axiom's hosts; no plaintext `host` line
- [ ] `provision.sql` run by an administrator; passwords set with `\password` and stored in the secret manager
- [ ] `axiom-migrate` run with `migrate.env`; `--check` exits 0
- [ ] API with the app role, runners with the worker role, both `AXIOM_DATABASE_MIGRATIONS=external`; the owner URL in neither environment
- [ ] `axiom-admin database-check` exits 0 for the app role and the migration role, shows `"tls": true` and only `plpgsql`
- [ ] `AXIOM_DATABASE_ALLOW_LOOPBACK_PLAINTEXT` set nowhere
- [ ] `max_connections` and role connection limits sized per section 6
- [ ] encryption at rest on the database volumes and on every backup and WAL archive
- [ ] `/api/v1/ready` monitored on loopback; alerts on `database_unavailable` log lines
- [ ] upgrade procedure (section 8) written into the runbook, with a tested restore
