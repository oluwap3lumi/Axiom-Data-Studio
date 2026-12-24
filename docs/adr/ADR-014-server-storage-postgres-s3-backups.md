# ADR-014: Server storage — PostgreSQL metadata, S3-compatible artifacts, backups

- Status: accepted (P8.2, 2026-12-24)

## Context

Build.md P8 asks for "PostgreSQL metadata migration, object storage adapter, … encryption and backups". Up to P8.1 every deployment kept metadata in SQLite and artifact content as files under `AXIOM_HOME`. That fits one computer but not several API or runner hosts. Local mode must stay unchanged and must not need Docker.

## Decisions

1. **Both stores are optional and chosen by settings.**
   - `AXIOM_DATABASE_URL` (`postgresql://…`) moves metadata to PostgreSQL.
   - `AXIOM_S3_BUCKET`, with `AXIOM_S3_ENDPOINT`, `AXIOM_S3_PREFIX`, credentials and encryption settings, moves artifact content to S3-compatible object storage.
   - With neither set, nothing changes: SQLite plus blobs on disk.
   - The two are independent. Server mode (`AXIOM_AUTH=oidc`, ADR-013) does not require them; a single-host deployment can stay on SQLite.
2. **pg8000 is the PostgreSQL driver.** It is pure Python and BSD-3-Clause, and SQLAlchemy supports it as `postgresql+pg8000`. The psycopg drivers are faster but LGPL-licensed, and AGENTS.md asks us not to take on copyleft terms without review. Switching later means changing one function (`persistence/db.make_postgres_engine`).
3. **Same transaction contract as SQLite.**
   - Every write transaction first takes one transaction-scoped advisory lock (`pg_advisory_xact_lock`), so writes run one at a time, as with SQLite's `BEGIN IMMEDIATE`.
   - The existing read-check-write logic therefore keeps its guarantees without a rewrite: unique names, revision numbers, job claims and the audit hash chain.
   - Reads take no lock and run under READ COMMITTED.
   - Cost: throughput is limited to one writer at a time across all hosts. Transactions are short, so this is acceptable at the scale P8.5 will measure. Finer-grained locking needs load evidence first.
4. **Portable schema fixes.**
   - Two foreign keys referenced tables created later in the same migration (`datasets` ↔ `dataset_versions`, `workflows` ↔ `workflow_revisions`). SQLite accepts that; PostgreSQL does not. On PostgreSQL the constraint is now added once both tables exist; SQLite migrations run exactly as before.
   - The job queue ordered by SQLite's hidden `rowid`. Migration `0013_job_queue_seq` adds an explicit, unique `queue_seq` (existing SQLite rows keep their rowid order) and the queue orders by it.
5. **The object store is the durable copy; `AXIOM_HOME/blobs` becomes a cache.**
   - `LocalArtifactStore` takes an optional `BlobRemote`. `commit_file` returns only after the upload succeeds.
   - On a cache miss, `resolve` downloads into staging, checks the content against the sha256 in its name, and only then moves it into the cache. Engine code keeps reading local, verified files.
   - Object keys are `<prefix>blobs/sha256/…`, so they never contain user input.
   - Each upload carries its sha256 as metadata and as an S3 `ChecksumSHA256`, which the server checks. The test server rejects a wrong checksum with `BadDigest`.
   - The orphan report lists the bucket in server mode. Nothing is deleted.
6. **Encryption.**
   - *In transit:* PostgreSQL connections to any host other than this computer use TLS with certificate and host-name verification (TLS 1.2 or later, optional `AXIOM_DATABASE_CA_FILE`). URL query options that could weaken this are refused. The S3 endpoint must be https unless it is on this computer, and certificates are verified (optional `AXIOM_S3_CA_FILE`).
   - *At rest:* with `AXIOM_S3_SSE=AES256` or `aws:kms` (plus `AXIOM_S3_KMS_KEY_ID`), every upload requests server-side encryption. An upload the store does not confirm as encrypted fails with `object_store_unencrypted`. PostgreSQL storage encryption is the database operator's job (disk or cloud volume encryption).
   - *Not done:* Axiom does not encrypt backup archives itself. Store them on encrypted media. This is listed in the threat model.
7. **One backup format for both storage setups.**
   - The archive (`metadata.sqlite`, the referenced blobs and a manifest with checksums) is unchanged.
   - From PostgreSQL, every table is read in a single `REPEATABLE READ, READ ONLY` transaction (one consistent snapshot) into a SQLite file with the same schema. Blobs are read through the store, so they are downloaded and checked.
   - Restore into server storage needs an empty directory and an empty database. It verifies the archive, uploads every blob, then copies the metadata in one transaction under the write lock. References to rows copied later (self-references and the two cycles above) are filled in at the end.
   - The same path moves a local workspace onto server storage, and back: back up locally, then restore with `AXIOM_DATABASE_URL` and `AXIOM_S3_*` set. There is no separate migration tool.
8. **Test services.** `deploy/test/compose.yaml` adds:
   - `postgres:18.7` (PostgreSQL License).
   - `chrislusf/seaweedfs:4.59` (Apache-2.0) as the S3-compatible server. MinIO, named in the P8 plan, archived its community edition in 2026 and no longer publishes images, so it is not used.
   - All credentials in the file are fixed, public test values.
9. **The whole suite runs on server storage.** With `AXIOM_TEST_DATABASE_URL` and `AXIOM_TEST_S3_*` set, every test gets its own database (cloned from a migrated template) and its own key prefix. CI job `server-storage` (Linux) runs every Python test this way. `tests/integration/test_server_storage.py` covers what only exists there:
   - Moving a workspace from SQLite to PostgreSQL + S3 and back, with identical API results.
   - Two hosts sharing one database and bucket: jobs queued on one run on the other, and a name race allows exactly one winner.
   - A tampered object is refused before it reaches the cache.
   - Wrong credentials stop start-up.

## Consequences

- Several API and runner hosts can share one deployment's metadata and artifacts. Each keeps its own cache and staging space. The model signing key (`secrets/model_signing_key`) must be the same on every host; distributing it is the operator's job until P8.3/P8.5.
- SeaweedFS answers server-side encryption requests with an internal error in its default setup. The encryption check is therefore tested against a stub client only. It has not been tried against a provider that really encrypts, such as AWS S3.
- Without TLS, PostgreSQL works only on this computer. Remote databases need a certificate the client trusts.
- Upgrading old SQLite workspaces is covered by migration `0013`. Downgrade scripts exist but are not tested on PostgreSQL.
