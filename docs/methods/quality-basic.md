# Method: `quality.basic` v1 — data-quality rules

**Implementation:** `packages/engine/src/axiom_engine/quality/basic.py` (DuckDB over the immutable Parquet snapshot). Exact counts; evidence capped (default 20 rows per rule, max 100).

Every result reports: status, **denominator** (`n_evaluated`), exclusions (`n_excluded`), failures (`n_failed`), `failure_rate = n_failed / n_evaluated` (undefined → `null` + reason when `n_evaluated = 0`), the threshold `max_failure_rate`, and evidence rows identified by 1-based snapshot row number. Status: `passed` if `failure_rate ≤ max_failure_rate` (default 0), `failed` otherwise, `not_evaluated` if undefined.

| Rule | Evaluated rows | Failure | Notes |
|---|---|---|---|
| `import_type_conformance` (always) | snapshot rows + rejected source records | records rejected at import (parse/cast) | taken from the version's recorded rejections; threshold 0 |
| `not_null(column)` | all rows | value is null | |
| `unique(columns…)` | rows with no null in any key column | row belongs to a key group with more than one row | details: `duplicate_key_groups`, `excess_rows = n_failed − groups` |
| `range(column, min?, max?, inclusive)` | non-null (and non-NaN for floats) | below min / above max (`<`/`>` if inclusive, `≤`/`≥` if exclusive) | numeric or temporal columns; temporal bounds are ISO-8601; infinities are evaluated |
| `allowed_values(column, values)` | non-null | canonical text not in the list | text, integer and boolean columns; exact, case-sensitive; booleans as `true`/`false` |

Rules are validated against the schema before a job is queued (`invalid_rule`, HTTP 422): unknown columns, range on non-numeric/non-temporal columns, unparseable bounds, allowed-values on float/decimal/temporal columns.

**Interpretation:** a failed rule describes rows of this version that violate a declared expectation. It does not explain causes and is not a statistical test.

**Verification:** `tests/golden/test_quality_golden.py` checks every rule against hand-derived counts and row numbers for the 8-row golden fixture (documented in the test header), plus thresholds, empty datasets and invalid configurations.

## Exports

`quality.csv` (one row per rule) and `quality.json` (full envelope with evidence) are stored as artifacts linked to the run. CSV text cells are neutralised against spreadsheet formula injection (see `reporting/exports.py`); numbers are never altered.
