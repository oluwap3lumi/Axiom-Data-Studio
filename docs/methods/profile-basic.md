# Method: `profile.basic` v1 — exact dataset profile

**Implementation:** `packages/engine/src/axiom_engine/profiling/basic.py` (DuckDB SQL over the immutable Parquet snapshot).
**Mode:** exact only — every row is read; no sampling. (Sampled mode is not implemented and is rejected by the API.)

## Definitions

| Quantity | Definition |
|---|---|
| `row_count` | rows in the snapshot (rejected source lines are not rows; see the version's `rejected_line_count`) |
| `duplicate_row_count` | `row_count − count(DISTINCT all columns)`: rows identical to an earlier row; nulls compare equal, NaN compares equal to NaN (DuckDB semantics) |
| `null_count`, `null_rate` | missing values; `null_rate = null_count / row_count`, **undefined (null) when `row_count = 0`** |
| `distinct_count` | distinct **non-null** values |
| `finite_count` | numeric values that are not null, NaN or ±∞ |
| `nan_count`, `pos_inf_count`, `neg_inf_count` | counted separately, excluded from all statistics below |
| `min`, `max`, `mean` | over finite values; decimals keep exact min/max (rendered as strings) |
| `std`, `variance` | **sample** convention, denominator *n − 1*; undefined when *n* < 2. Variance carries squared units |
| quantiles p05/p25/p50/p75/p95 | `quantile_cont` = linear interpolation between order statistics (Hyndman & Fan type 7, same as NumPy's default `linear`), computed on `DOUBLE` |
| histogram | 20 equal-width bins over [min, max] of finite values; last bin closed; single bin if min = max |
| box summary | Q1/median/Q3 (type 7), fences Q1 − 1.5·IQR and Q3 + 1.5·IQR; whiskers = most extreme values inside the fences; outlier **counts** only |
| top values | 20 most frequent non-null values (string and integer columns), ties ordered by value; `other_count` = remaining non-null rows |
| string extras | empty-string count and whitespace-only count (distinct from null), min/max length |
| correlation | Pearson *r* for up to 20 numeric columns, pairwise-complete **finite** pairs; `n_pairs` reported per pair; undefined with a reason when *n* < 3 or either column has zero variance |

## Warnings and limitations

- `identifier_like`: every value unique and non-null in a string/integer column — numeric summaries of identifiers are usually not meaningful.
- Profiles describe one dataset version and imply no causation; Pearson captures linear association only.

## Verification

`tests/golden/test_profile_golden.py` checks the 8-row synthetic fixture against hand-derived values (documented inline) and against Python's `statistics` module (independent implementation): mean 113.107142857…, sample s.d. = `statistics.stdev`, type-7 quartiles 80 / 95 / 160.375, duplicate rows 1, Pearson *r* on 6 complete pairs, NaN/±∞ separation, constant-column and empty-dataset undefined cases.

## Sampled mode (`mode: "sample"`)

- Rows are drawn with DuckDB's reservoir sampler: `USING SAMPLE reservoir(n ROWS) REPEATABLE (seed)`, executed **single-threaded** because DuckDB guarantees repeatable samples only without multithreading. Same snapshot + same `sample_size` + same `seed` ⇒ identical profile (tested).
- `population.exact = false`, `sampling_method`, `sample_seed`, `n_total` (all rows) and `n_used` (sampled rows) are recorded; `result.row_count` stays the exact full row count and `result.profiled_row_count` is the sample size. All other statistics, including null/distinct/duplicate counts, describe the **sample** and are labelled as estimates in `limitations`.
- If the dataset has no more rows than `sample_size`, every row is profiled exactly and a `sample_not_needed` notice is attached. A sample is never reported where none was taken.

## Exports

Each profile run stores `profile.json` (full envelope), `profile.csv` (one row per column; text cells neutralised against formula injection, numbers unchanged) and `profile.html` (static summary; no scripts or external resources; downloaded as an attachment with a sandboxing CSP).

## Scatter plots

`GET /dataset-versions/{id}/scatter?x=&y=&max_points=` returns finite (x, y) pairs. `n_pairs` is exact; when it exceeds `max_points` (≤ 5,000) the points are a seeded, single-threaded reservoir sample and the response says so.
