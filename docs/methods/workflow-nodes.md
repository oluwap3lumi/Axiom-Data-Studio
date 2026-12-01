# Built-in workflow nodes (v1)

All nodes are versioned (`type` v1). Table outputs keep a deterministic row order. Diagnostics listed are recorded on every node run. The authoritative config schemas are served by `GET /api/v1/node-types`.

| Node | Semantics (exact definitions) | Diagnostics / guards |
|---|---|---|
| `dataset.source` | Reads one immutable dataset version. `latest` is resolved to an exact version at run submission. | version id, digest |
| `transform.select` / `transform.drop` | Keep / remove listed columns. Dropping all columns is invalid. | rows in/out |
| `transform.rename` | Rename columns; result names must be unique case-insensitively and not use the reserved `__axiom` prefix. | |
| `transform.cast` | Convert types with `TRY_CAST`. `on_error=fail` (default): any non-null value that cannot convert fails the node with per-column counts. `on_error=null`: such values become null and are counted/warned. Units are preserved. | unconvertible values by column |
| `transform.filter` | Typed predicates (`eq ne lt lte gt gte between in not_in is_null not_null contains starts_with ends_with`), combined with and/or. Values are validated against the column type (ISO-8601 for dates). **SQL null semantics**: a comparison with null is not true, so the row is removed — counted separately. | rows kept/removed, removed due to nulls |
| `transform.missing` | `drop_rows` (any listed column null), `fill_value` (typed constant), `fill_mean` (finite values; float/decimal), `fill_median` (linear interpolation for float/decimal; *lower median* for integers, i.e. an observed value). Statistics come from this node's input; NaN is not null. | nulls by column, rows dropped, fill values used |
| `transform.deduplicate` | One row per key (or per fully identical row), keeping the first/last in current order. Nulls compare equal. | rows removed |
| `transform.sort` | Stable sort (ties keep prior order); per-key direction and null placement. | |
| `transform.derive` | Safe expression (see ADR-005 §7). Division by zero ⇒ null (counted). Unit rules: +/−/comparisons require equal units; ×/÷ drop units unless declared. | zero-denominator rows, null results |
| `transform.aggregate` | Group by keys (nulls form a group). `count_rows`, `count` (non-null), `count_distinct`, `sum` (integer sums are int64 and fail on overflow; decimal sums exact with the input scale; float sums ignore NaN), `mean`/`median`/`std` (finite values; `std` uses n−1; median linear interpolation), `min`/`max`. Units carry over except counts. Output ordered by group keys (nulls last). | groups, rows with null group key |
| `transform.join` | `inner left right full semi anti` on typed-compatible keys. Required `expect` cardinality is validated against matching keys (see ADR-005 §6); `on_violation` fail/warn. Same-named key columns are emitted once (coalesced for right/full joins); other right-side collisions get `right_suffix`. | left/right rows, null-key rows, matched/unmatched rows per side, matched pairs, duplicated keys per side, many-to-many keys, expected vs actual cardinality |
| `transform.union` | Stack `top` then `bottom`, columns matched by name; identical names, types and units required (integer+float widens to float). Optional exact-duplicate removal keeping the first. | |
| `quality.validate` | `quality.basic` v1 rules (see quality-basic.md) on the table; passes the table through and emits the report. `on_fail=stop` fails the node *after* storing the report; descendants are skipped. | passed / failed / not evaluated |
| `analysis.profile` | `profile.basic` v1 (exact or seeded sample). | exact, profiled rows |
| `export.file` | CSV (UTF-8, header; text cells beginning with `= + - @` TAB CR prefixed with `'` by default) or Parquet, in current row order. Side effect: never cached. | format, rows |

Verification: `tests/golden/test_workflow_gate.py` (hand-computed revenue totals, cache replay/invalidation, determinism, cardinality violations, fail-fast, quality gate, cancellation), `tests/unit/test_workflow_nodes.py` (validation errors, expression safety, per-node semantics), `tests/integration/test_api_workflows.py`, `tests/integration/test_cli_parity.py` (API/runner vs CLI byte-identical outputs; emitted SQL equals engine output).
