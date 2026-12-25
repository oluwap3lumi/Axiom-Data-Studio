# ADR-016: Read-only connectors, connector secrets and outbound address checks

- Status: accepted (P8.4, 2026-12-25)

## Context

Build.md P8 asks for "read-only SQLAlchemy/dlt database connectors (Postgres, SQL Server etc.), API connectors with SSRF protection, secret manager, incremental watermark/CDC where supported, schema drift, idempotent loads and connector health."

Until now data entered Axiom only as uploaded files. A connector changes three things:

- Axiom now holds credentials for other systems.
- Axiom makes outbound connections to addresses that users choose.
- A source changes between loads.

The project owner chose (2026-12-25):

- Sources: PostgreSQL and SQL Server.
- Loader: Axiom's own, not dlt.
- Secrets: encrypted in Axiom's metadata database.
- APIs: a generic read-only REST source.
- Incremental loads: by watermark column. Change data capture from database logs is out of scope.

Constraints:

- AGENTS.md: treat connector payloads as untrusted; never log tokens or connection strings; no copyleft dependencies without review; raw snapshots are immutable; every output can be traced back to its inputs.
- Local mode must keep working without Docker or a cloud account.

## Decisions

1. **The connector code lives in `axiom_api.connectors`; the analytical engine does not change.**
   - A load turns a source into a Parquet extract (`load.py`). It then goes through the existing Parquet import (`inspect_parquet` → `import_parquet`) and the shared `record_version` path, like an upload.
   - Every loaded version therefore gets:
     - the same typing and rejects handling as an upload;
     - a profile job;
     - lineage to its raw artifact (kind `connector_extract`).
2. **Drivers (all permissively licensed):**
   - PostgreSQL: `pg8000` (BSD-3-Clause), already used for metadata. The psycopg drivers are LGPL and were not chosen.
   - SQL Server: `python-tds` (MIT) with `pyOpenSSL` (Apache-2.0) for TLS. `pymssql` is LGPL; ODBC drivers would need system packages.
   - No SQLAlchemy dialects and no dlt. Axiom runs only two kinds of SQL against a source:
     - catalogue queries on `information_schema`;
     - one generated `SELECT` of quoted column names, with an optional `WHERE watermark >= %s`.
   - Users never send SQL to a source. Schema, table and column names are quoted by Axiom and never spliced in unquoted.
3. **Read-only.**
   - PostgreSQL sessions run with `default_transaction_read_only = on` and a `statement_timeout`. A write fails even when the login could write; `test_postgres_sessions_are_read_only` checks this.
   - SQL Server sessions connect with read-only intent, but the server does not enforce it.
   - The documented control is a login that may only read. The UI and README say so.
4. **Outbound address checks (`netguard`), applied to every connection, database and REST alike.**
   - Axiom resolves the host name once and checks every address it gets. It then connects to a checked address itself and passes the connected socket to the driver (`sock=` in pg8000 and pytds). For REST, the URL names the checked address while the Host header, TLS SNI and certificate check use the host name. A DNS answer that changes between check and connect therefore cannot redirect the connection.
   - Refused in every mode:
     - Axiom's own metadata database, object store and API endpoints;
     - unspecified and multicast addresses;
     - link-local addresses (cloud metadata, 169.254.169.254) unless allow-listed.
   - Refused in server mode: every non-global address (private, loopback, shared, reserved), unless `AXIOM_CONNECTOR_ALLOWED_HOSTS` lists the host name or a network that contains it.
   - Local mode allows private addresses (a database on the same computer or LAN is the normal case).
   - IPv4-mapped IPv6 addresses are judged as the IPv4 address they carry.
   - The API checks the target when a connection is created, for a fast error. The runner checks again at every connection.
5. **REST is GET-only, JSON-only and bounded.**
   - HTTPS is required. Plain HTTP is allowed only for a loopback host.
   - Redirects are never followed. Every page must keep the base URL's origin.
   - Each answer is capped in bytes. Loads are capped in pages and rows.
   - Responses must be `application/json` (or `+json`).
   - Pagination styles: none, `Link: rel="next"`, cursor, page number, offset.
   - Credentials go in one header, as `<scheme> <secret>`. `trust_env=False` ignores proxy variables.
6. **Secrets are stored encrypted and never returned.**
   - AES-256-GCM (from `cryptography`).
   - The key comes from `AXIOM_SECRETS_KEY` (base64, 32 bytes) or from `<AXIOM_HOME>/secrets/connector_key`, which is created with mode 0600 on first use.
   - The associated data binds each ciphertext to its secret id and project. A ciphertext copied to another row or project fails to decrypt.
   - Each row stores a key fingerprint. A changed key gives `secrets_key_mismatch`, not garbage.
   - The API has create, list and rotate. Lists show names and the connections that use each secret, never values.
   - Job code never reads the secrets table (it is `DENIED` in the project scope). The runner process decrypts the one secret a job needs, checks it belongs to the job's project, and hands it to the job in memory (`JobContext.secret`, excluded from `repr`). It is not written to the payload, result, logs or audit events.
   - Job processes no longer receive `AXIOM_SECRETS_KEY`.
7. **Roles.**
   - Creating or rotating a secret, and creating a connection, need the project **owner** role, because a connection decides which host receives a secret.
   - Editors can check connections, add dataset sources and run loads. Viewers can read.
8. **Loads are deterministic and idempotent.**
   - Rows go into a DuckDB table with column-wise inserts, in the job's own DuckDB context.
   - The result is written with one thread and `ORDER BY ALL`, with the session time zone set to UTC.
   - If the extract's digest equals the previous version's raw extract, the load reports `unchanged` and creates no version. Running a load twice is harmless.
   - The API returns the queued or running load instead of starting a second one for the same source.
9. **Incremental loads by watermark.**
   - Axiom reads rows with `watermark >= last maximum`. The boundary is re-read on purpose, because rows can share a watermark value.
   - It merges them into the previous extract by the key columns. The row with the newer watermark wins; on a tie, the fresh row wins.
   - Null or duplicate keys fail the load.
   - Deleted source rows are not seen. This is documented in the UI and the API schema; a full load removes them.
   - For REST, the last watermark is sent in a query parameter the user names, and the API does the filtering.
10. **Schema drift.**
    - Each load compares its columns and types with the previous extract.
    - `additive` (the default) accepts new columns; older rows get nulls. `strict` fails on any change.
    - Removed or retyped columns always fail with the full drift report.
    - Columns of types Axiom cannot read (binary, arrays, user-defined types) are skipped with a warning, unless selected explicitly, in which case the load fails.
11. **Health.** `connector.check` lists tables (databases) or probes the base URL (REST). Every check and every load updates the connection's `health_status`, time and error code/message (never values or credentials).
12. **Sandbox.** A connector job's process may open TCP to the source's port as well as the metadata and storage ports (Landlock ABI ≥ 4 on Linux). The port comes from the stored connection, not from the job payload. A CA file named in `AXIOM_CONNECTOR_CA_FILE` is readable.

## Consequences

- New tables `connector_secrets`, `connections`, `dataset_sources` (migration `0015_connectors`). New job kinds `connector.check`, `connector.load`.
- Tests:
  - Unit tests: address checks (private, mapped, rebinding-style mixed answers, metadata, allow-list, Axiom's own endpoints), secret binding and tampering, contract validation, loader drift/merge/determinism/limits.
  - A local fake REST API: pagination styles, refused redirects, refused other origins, non-JSON, size and page limits, credentials, and TLS with a generated CA proving certificate checks against the host name while pinned to the address.
  - Real PostgreSQL 18 and SQL Server 2025 containers: health, full and incremental loads, drift, unreadable tables, wrong passwords and read-only sessions.
  - A load inside the sandboxed job process.
- SQL Server's container image is a Microsoft product. The owner accepted its licence terms for testing only; it runs in `deploy/test/compose.yaml` and the Linux CI services job and is never shipped.
- The secrets key is a new item for operators to keep and back up. Backups contain ciphertexts but not the key, unless the key file lives in the backed-up home; the README says to store it separately.
- Limitations (also in the threat model):
  - No change data capture.
  - No custom SQL sources.
  - No OAuth flows; tokens are entered as secrets.
  - SQL Server read-only is advisory; use a read-only login.
  - DNS lookups are not covered by Landlock (UDP).
  - A REST API that ignores the `since` parameter makes "incremental" loads read everything; the merge keeps them correct.

## References

- pg8000 `connect(sock=…)`: https://github.com/tlocke/pg8000
- python-tds `connect(sock=…, cafile=…, validate_host=…)`: https://python-tds.readthedocs.io/
- httpx `extensions={"sni_hostname": …}`: https://www.python-httpx.org/advanced/extensions/
- AESGCM: https://cryptography.io/en/latest/hazmat/primitives/aead/
- OWASP SSRF Prevention Cheat Sheet: https://cheatsheetseries.owasp.org/cheatsheets/Server_Side_Request_Forgery_Prevention_Cheat_Sheet.html
