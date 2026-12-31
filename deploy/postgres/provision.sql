-- Axiom Data Studio: PostgreSQL roles, database and schema with least privilege (ADR-023).
--
-- Run once per deployment by a database administrator (a superuser, or the managed
-- service's administrator role), over TLS, with psql 15 or later:
--
--   psql "host=db.example.org dbname=postgres user=dbadmin sslmode=verify-full" \
--        -v db=axiom -v schema=axiom -f deploy/postgres/provision.sql
--
-- Then give each role a password with psql's \password (it sends only a SCRAM hash; never
-- put passwords in this file, on a command line or in shell history):
--
--   \password axiom_owner
--   \password axiom_app
--   \password axiom_worker
--
-- and run `axiom-migrate` as the owner (docs/deployment/postgresql.md). The script is
-- idempotent and never drops or rewrites data: existing roles, the database and the schema
-- are kept, only their attributes and privileges are set as below.
--
-- Roles (names can be changed with -v owner=... -v app=... -v worker=...):
--   owner   owns the schema and every table; used only by axiom-migrate and restore
--   app     the API: reads and writes rows, never the schema (table grants by axiom-migrate)
--   worker  the runner: the tables jobs need, nothing about users, sessions or the audit log
-- None is a superuser or may create roles or databases, replicate or bypass row security.
-- No extensions are created: Axiom needs none.

\set ON_ERROR_STOP on
\if :{?db}
\else
  \set db axiom
\endif
\if :{?schema}
\else
  \set schema axiom
\endif
\if :{?owner}
\else
  \set owner axiom_owner
\endif
\if :{?app}
\else
  \set app axiom_app
\endif
\if :{?worker}
\else
  \set worker axiom_worker
\endif
\if :{?owner_connections}
\else
  \set owner_connections 5
\endif
\if :{?app_connections}
\else
  \set app_connections 60
\endif
\if :{?worker_connections}
\else
  \set worker_connections 60
\endif

SET password_encryption = 'scram-sha-256';

-- Refuse names that would demote or reuse an administrator, and duplicate names.
SELECT format('DO $refuse$ BEGIN RAISE EXCEPTION %L; END $refuse$',
              'refusing: role ' || rolname || ' is a superuser or administrator; '
              || 'give Axiom dedicated roles')
  FROM pg_roles
 WHERE rolname IN (:'owner', :'app', :'worker')
   AND (rolsuper OR rolcreaterole OR rolreplication OR rolbypassrls)
\gexec
SELECT format('DO $refuse$ BEGIN RAISE EXCEPTION %L; END $refuse$',
              'refusing: the owner, app and worker roles must be three different roles')
 WHERE cardinality(ARRAY(SELECT DISTINCT unnest(ARRAY[:'owner', :'app', :'worker']))) <> 3
\gexec
SELECT format('DO $refuse$ BEGIN RAISE EXCEPTION %L; END $refuse$',
              'refusing: role names must be lower case a-z, 0-9 and _ (not pg_*)')
  FROM unnest(ARRAY[:'owner', :'app', :'worker']) AS r
 WHERE r !~ '^[a-z_][a-z0-9_]{0,62}$' OR r LIKE 'pg\_%'
\gexec

-- Roles: created without a password (set it with \password), never administrators.
SELECT format('CREATE ROLE %I LOGIN', r)
  FROM unnest(ARRAY[:'owner', :'app', :'worker']) AS r
 WHERE NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = r)
\gexec
SELECT format('ALTER ROLE %I LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION '
              'NOBYPASSRLS INHERIT CONNECTION LIMIT %s', r, n)
  FROM (VALUES (:'owner', :'owner_connections'),
               (:'app', :'app_connections'),
               (:'worker', :'worker_connections')) AS v(r, n)
\gexec

-- The database, owned by the owner role. Nobody else may connect or create anything in it.
SELECT format('CREATE DATABASE %I OWNER %I ENCODING %L TEMPLATE template0', :'db', :'owner', 'UTF8')
 WHERE NOT EXISTS (SELECT 1 FROM pg_database WHERE datname = :'db')
\gexec
SELECT format('REVOKE ALL ON DATABASE %I FROM PUBLIC', :'db')
\gexec
SELECT format('REVOKE ALL ON DATABASE %I FROM %I, %I', :'db', :'app', :'worker')
\gexec
SELECT format('GRANT CONNECT ON DATABASE %I TO %I, %I, %I', :'db', :'owner', :'app', :'worker')
\gexec
SELECT format('ALTER ROLE %I IN DATABASE %I SET search_path = %I', r, :'db', :'schema')
  FROM unnest(ARRAY[:'owner', :'app', :'worker']) AS r
\gexec

\connect :"db"
SET password_encryption = 'scram-sha-256';

-- The schema: the owner creates tables in it; the app and worker roles may only use it.
SELECT format('CREATE SCHEMA IF NOT EXISTS %I AUTHORIZATION %I', :'schema', :'owner')
\gexec
SELECT format('GRANT USAGE, CREATE ON SCHEMA %I TO %I', :'schema', :'owner')
\gexec
SELECT format('REVOKE ALL ON SCHEMA %I FROM PUBLIC', :'schema')
\gexec
SELECT format('REVOKE CREATE ON SCHEMA %I FROM %I, %I', :'schema', :'app', :'worker')
\gexec
SELECT format('GRANT USAGE ON SCHEMA %I TO %I, %I', :'schema', :'app', :'worker')
\gexec
-- Nobody but the database owner may create objects in the default schema either.
REVOKE CREATE ON SCHEMA public FROM PUBLIC;

\echo
\echo 'Roles, database and schema are ready. Next:'
\echo '  1. \\password for each of the three roles (from this psql session).'
\echo '  2. axiom-migrate with AXIOM_DATABASE_URL and AXIOM_DATABASE_MIGRATION_URL as the owner,'
\echo '     AXIOM_DATABASE_APP_ROLE and AXIOM_DATABASE_WORKER_ROLE set: it creates the tables'
\echo '     and grants the app and worker roles their privileges.'
\echo '  3. Start the API as the app role and the runner as the worker role, both with'
\echo '     AXIOM_DATABASE_MIGRATIONS=external.'
