-- Axiom Data Studio: move an existing deployment's tables to the owner role (ADR-023).
--
-- For deployments that ran with one database role (which created and owns the tables) and
-- now separate the owner, app and worker roles. Run provision.sql first, with -v schema=
-- the schema the tables are in (usually public) and -v db= the existing database, then:
--
--   psql "host=db.example.org dbname=axiom user=dbadmin sslmode=verify-full" \
--        -v schema=public -v from_role=axiom -v owner=axiom_owner \
--        -f deploy/postgres/transfer-ownership.sql
--
-- Only ownership changes: no table, row, index or constraint is dropped or rewritten, and
-- everything happens in one transaction (all objects move, or none). Take a backup first
-- (axiom-admin backup) as for any production change.

\set ON_ERROR_STOP on
\if :{?schema}
\else
  \set schema public
\endif
\if :{?owner}
\else
  \set owner axiom_owner
\endif
\if :{?from_role}
\else
  \echo 'set -v from_role=<the role that owns the tables now>'
  \quit
\endif

BEGIN;
SELECT format('DO $refuse$ BEGIN RAISE EXCEPTION %L; END $refuse$',
              'refusing: role ' || :'owner' || ' does not exist; run provision.sql first')
 WHERE NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = :'owner')
\gexec
SELECT format('ALTER TABLE %I.%I OWNER TO %I', schemaname, tablename, :'owner')
  FROM pg_tables
 WHERE schemaname = :'schema' AND tableowner = :'from_role'
 ORDER BY tablename
\gexec
SELECT format('ALTER SEQUENCE %I.%I OWNER TO %I', schemaname, sequencename, :'owner')
  FROM pg_sequences
 WHERE schemaname = :'schema' AND sequenceowner = :'from_role'
\gexec
SELECT format('ALTER VIEW %I.%I OWNER TO %I', schemaname, viewname, :'owner')
  FROM pg_views
 WHERE schemaname = :'schema' AND viewowner = :'from_role'
\gexec
SELECT format('ALTER SCHEMA %I OWNER TO %I', nspname, :'owner')
  FROM pg_namespace
 WHERE nspname = :'schema' AND nspname <> 'public'
   AND nspowner = (SELECT oid FROM pg_roles WHERE rolname = :'from_role')
\gexec
COMMIT;

\echo 'Ownership moved. Next: axiom-migrate as the owner role (it grants the app and worker'
\echo 'roles their privileges), then restart the API and runner with their own roles and'
\echo 'AXIOM_DATABASE_MIGRATIONS=external. The previous role keeps no table ownership.'
