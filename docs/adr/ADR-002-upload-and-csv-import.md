# ADR-002: Upload, inspection and CSV import flow

- **Status:** accepted (records deviations from the Build.md §4.3 endpoint table)
- **Date:** 2026-12-01

## Decision

Import is two-phase so the user confirms the schema before anything is snapshotted (Build.md §5 first-run UX):

1. `POST /projects/{id}/uploads` — **raw body** (`application/octet-stream`) with `X-Axiom-Filename` (display only, sanitised). The size limit is enforced from `Content-Length` and again while streaming into `staging/`. The file is probed (empty/ZIP/Parquet/NUL-byte checks) and sniffed *before* any metadata is written; only then is it committed to the blob store as an immutable `raw_source` artifact. If automatic sniffing cannot parse it (`csv_unreadable`), the upload is kept and `inspection_error` is returned so the user can re-inspect with explicit options.
2. `POST /uploads/{id}/inspect` — re-run inspection with explicit dialect (encoding, delimiter, header…).
3. `POST /projects/{id}/datasets/import` — JSON body with the confirmed `CsvImportOptions` (every source column listed in order, with name, logical type, decimal precision/scale, optional unit, include flag, and the row-error policy). Returns `202` + job. On success the runner chains a `dataset.profile` job.

**Deviation:** Build.md lists "validate multipart" for the import endpoint. Multipart parsing (python-multipart) spools to a temporary file outside `AXIOM_HOME` before application code can enforce limits; a raw streamed body lets us enforce the limit while streaming, keep staging on the workspace volume and avoid an extra dependency. The two-step flow also matches the required confirm-schema UX.

### Parsing and validation

- DuckDB `sniff_csv` (strict first). If strict detection fails or yields a single column, a tolerant sniff (`ignore_errors=true`) is used for *detection only* and an `inconsistent_rows` warning is shown; suggested types are then conservative (often text).
- Import uses `read_csv(..., auto_detect=false, columns={c0: TYPE, …}, store_rejects=true)`. Positional internal names keep untrusted header text out of reader arguments; the user's names are applied in the `SELECT`.
- Rows failing parse/cast are counted per source line from DuckDB's `reject_errors` and stored as capped (1,000) evidence (`import_rejects` artifact). With `on_row_error=fail` any rejection fails the job and no snapshot is created. Exception/log messages contain only codes, counts and line numbers — never raw values.
- Session `TimeZone='UTC'`; `timestamp_tz` values without an offset are interpreted as UTC and a warning says so.
- Snapshot: `COPY … TO normalized.parquet (FORMAT parquet, COMPRESSION zstd)`; insertion order preserved; preview pages by `file_row_number`.

## Consequences

- Equivalent content may produce different Parquet bytes across DuckDB versions; version comparison must use schema + content, not byte identity (Build.md P1 gate).
- XLSX and Parquet ingestion were added in ADR-004 using the same upload/inspect/import flow; leading CSV lines are now an explicit `skip_rows` dialect field.

## References

- DuckDB CSV reader, sniffer and rejects tables: https://duckdb.org/docs/stable/data/csv/overview, https://duckdb.org/docs/stable/data/csv/auto_detection, https://duckdb.org/docs/stable/data/csv/reading_faulty_csv_files
