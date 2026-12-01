# ADR-001: Foundation architecture (P0/P1)

- **Status:** accepted (provisional pending owner review)
- **Date:** 2026-12-01
- **Context:** Build.md §3 (architecture), §3.1 (monorepo), §3.2 (runtime/storage), §4 (domain)

## Decision

1. **Modular monorepo** exactly as Build.md §3.1:
   - `packages/engine` → `axiom_engine` (contracts, storage, ingestion, profiling, execution). Depends only on Pydantic and DuckDB. Never imports API/runner/web.
   - `apps/api` → `axiom_api` (FastAPI routes, auth, SQLite metadata repositories, Alembic migrations, job-queue primitives).
   - `apps/runner` → `axiom_runner` (claim/heartbeat/execute/finalize). Depends on the engine and on `axiom_api.persistence`/`axiom_api.jobs`/`axiom_api.services` — **not** on API routes. Persistence lives in `apps/api` because Build.md assigns "repositories, migrations" there; a separate metadata package can be extracted later without changing contracts.
   - `apps/web` → Next.js App Router UI with a BFF route handler (`/api/axiom/*`).
   - uv workspace (one `uv.lock`), pnpm workspace (one `pnpm-lock.yaml`).
2. **Metadata:** SQLAlchemy 2 + Alembic on SQLite (WAL, `foreign_keys=ON`, `busy_timeout=5000`, explicit `BEGIN`, short transactions). Metadata only — table data never enters SQLite or JSON payloads.
3. **Artifacts:** content-addressed, read-only blobs at `AXIOM_HOME/blobs/sha256/<2>/<62>`; per-operation `staging/<uuid>/` on the same volume for atomic `os.replace`. Metadata stores relative locators that are regex-validated on resolution (no user-supplied path components ever).
4. **Durable queue:** `jobs` + `runs` tables (1:1 for now). Atomic claim via a single `UPDATE … WHERE id = (SELECT … ORDER BY rowid LIMIT 1) AND state='queued' RETURNING`. Lease + heartbeat; expired leases → `interrupted`; retry creates a new job/run linked via `retry_of`. Cooperative cancellation: queued → cancelled immediately; running → `cancel_requested`, the heartbeat thread interrupts DuckDB, and the job is marked `cancelled` only after the handler actually stops.
5. **Per-run DuckDB:** each operation opens its own in-memory connection with explicit `threads`, `memory_limit`, temp directory, and extension auto-install/auto-load disabled. No shared writable DuckDB file.
6. **Auth (local mode):** a 256-bit service token generated per workspace (`AXIOM_HOME/secrets/service_token`, mode 0600 where supported). The API requires `Authorization: Bearer` on all routes except `/health`, uses `TrustedHostMiddleware` (loopback names only) and has **no CORS middleware**. The browser talks only to the Next.js BFF, which holds the token server-side and enforces loopback Host (DNS-rebinding defence), Fetch-Metadata, same-origin `Origin` and a custom `X-Axiom-CSRF` header on mutations. The API refuses to bind to non-loopback addresses.
7. **Contracts:** Pydantic models are authoritative. OpenAPI is exported without running a server (`scripts/export_openapi.py`), TS types are generated with `openapi-typescript`, and `pnpm check:types` fails on drift.
8. **Result envelope:** analytical methods return `EnvelopeBase` subclasses (method id/version/library version, inputs with digests, parameters, population with exact/sampled metadata, warnings, limitations, provenance with environment fingerprint+hash and run id). Semantic status is separate from job lifecycle state.

## Consequences

- One heavy job at a time (single runner). Concurrency beyond this needs a new ADR.
- If the process crashes between blob commit and the metadata transaction, an orphaned blob remains. It is harmless (content-addressed, never referenced) but a reconciliation/GC task is still outstanding.
- Windows has no POSIX file modes; the token file relies on the user profile ACLs. Local mode is not a multi-tenant security boundary.

## References

- DuckDB Python/concurrency/security: https://duckdb.org/docs/stable/clients/python/overview, https://duckdb.org/docs/current/connect/concurrency, https://duckdb.org/docs/current/operations_manual/securing_duckdb/overview
- SQLAlchemy pysqlite transaction recipe: https://docs.sqlalchemy.org/en/20/dialects/sqlite.html#serializable-isolation-savepoints-transactional-ddl
- FastAPI: https://fastapi.tiangolo.com/ ; uv workspaces: https://docs.astral.sh/uv/concepts/projects/workspaces/
