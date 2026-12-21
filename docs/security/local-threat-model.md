# Local-mode threat model (P0–P7)

Scope: single user, single machine, services bound to `127.0.0.1`. **Not** a multi-tenant or internet-facing security boundary.

| Threat | Control | Test |
|---|---|---|
| Other local web pages drive the API (CSRF) | browser never reaches the API; BFF requires same-origin `Origin`, Fetch-Metadata not cross-site, and `X-Axiom-CSRF: 1` on POST | `apps/web/tests/policy.test.ts`, E2E "BFF rejects cross-origin mutations" |
| DNS rebinding | BFF rejects non-loopback `Host`; API `TrustedHostMiddleware` | policy tests; `test_untrusted_host_rejected` |
| Unauthenticated API access by local processes | bearer service token on every route except `/health` | `test_unauthenticated_and_wrong_token_rejected` |
| Token leakage to browser | token read server-side only (`server-only` module); never in responses or bundles | manual: grep of `.next/static` for the token returned 0 files |
| Path traversal / symlinks | generated IDs only; regex-validated relative locators; symlink + containment checks; staging removal confined | `tests/security/test_paths_and_names.py` |
| Oversized uploads | Content-Length precheck + streaming limit (100 MiB default) | `test_upload_limits_and_formats` |
| Malicious/unsupported files | content-based format detection must match extension; NUL-byte/empty rejection; legacy/encrypted Office rejected; XLSX container checks (member count, 500 MiB expansion cap, compression ratio, path traversal, encrypted entries, macros rejected), cached values only, external links not resolved, defusedxml; encrypted Parquet rejected | `test_csv_ingestion.py`, `test_xlsx_parquet.py`, `test_upload_limits_and_formats` |
| Spreadsheet formula injection in exports | text cells starting with `=` `+` `-` `@`, tab or carriage return are prefixed with `'`; numbers untouched | `test_csv_formula_injection_escaping` |
| Script execution from exported HTML | all text escaped, no scripts/resources, downloaded as attachment with `CSP: default-src 'none'; sandbox` | `test_exports_from_envelopes`, `test_profile_exports_quality_and_scatter` |
| Arbitrary SQL / file / network access via the SQL workspace | SQLGlot positive AST allowlist (single SELECT, allowlisted constructs/functions, approved relations only, no qualified names, table functions or file paths); regenerated SQL; isolated subprocess with only approved snapshots loaded, then `enable_external_access=false` + `lock_configuration=true`; row cap and hard timeout | `tests/security/test_sql_workspace.py` (25 attack queries rejected; lockdown blocks file reads even when the policy is bypassed; timeout kills runaway queries) |
| Code execution via derived-column expressions | Python `ast` parse only (never evaluated); strict node/function allowlist; compiled to quoted SQL | `test_derive_rejects_unsafe_or_unsupported` |
| Cross-project data access in workflows | sources resolved and checked against the workflow's project; node cache and artifacts project-scoped | `test_invalid_documents_and_failed_runs` |
| SQL injection via column names | identifiers always quoted; internal positional names in reader calls; no aliases that can collide | `test_adversarial_column_names` |
| Sensitive data in logs/errors | engine errors carry codes/counts/line numbers only; unexpected errors return `internal_error` | `test_fail_mode_creates_no_snapshot`, `test_runner_success_failure_and_env` |
| Code execution via model deserialization (P4) | no model import/upload endpoint; raw model files not downloadable (403); bundles HMAC-SHA256-signed with a per-workspace key (owner-only file, excluded from backups), tag held in metadata; digest + HMAC verified before `pickle.loads`; exact library-environment match required | `tests/ml/test_bundle_predict.py::test_tampered_foreign_or_mismatched_bundles_are_refused`, `tests/integration/test_api_models.py::test_refusals` |
| AI copilot sends data without the user knowing (P7.3) | off by default; consent bound to provider, model and destination; metadata only by default; result values and rows need approval of the exact payload; full log of what was sent | `test_only_metadata_leaves_until_rows_are_approved`, `test_consent_is_required_and_bound_to_the_destination` |
| Prompt injection through dataset names, cells or titles (P7.3) | permissions never depend on model output: tool allowlist, schema validation, project scope, user approval; answers rendered as plain text | `test_injected_instructions_in_data_do_not_change_permissions`, `test_tools_are_scoped_validated_and_limited` |
| AI provider key exposure (P7.3) | read by the provider SDK only; not stored, returned or logged; the launcher passes it to the API process only; provider error text is not shown | `test_anthropic_adapter_request_and_replay`, `test_anthropic_adapter_errors_are_safe` |
| Fabricated numbers in AI text (P7.3) | values inserted from stored artifacts; untraceable numbers withheld | `test_values_come_from_the_artifact_and_inventions_are_withheld`, `tests/unit/test_copilot_ledger.py` |
| Extension download/load | DuckDB auto-install/auto-load disabled per connection | config in `ExecutionContext` |

Known gaps: job memory limits are enforced differently per platform (see ADR-006); rejected-row evidence intentionally stores raw source lines locally (shown only to the user); Windows token file protection relies on profile ACLs; orphaned blobs are reported but not removed (requires owner approval); copilot conversations, including rows the user approved, stay in the workspace database and its backups.
