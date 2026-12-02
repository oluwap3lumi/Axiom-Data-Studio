# Descriptive methods (P3.1): `desc.summary`, `desc.frequency`, `desc.crosstab`, `desc.missingness`, `desc.outliers`

All five methods are registered in `axiom_engine.stats.registry`. The same `run_method` serves the API (`POST /api/v1/dataset-versions/{id}/analysis-runs`, executed by the isolated runner), the CLI (`axiom analyze`) and workflow nodes (`analysis.<method id>`). Each returns a `StatEnvelope` (ADR-007): method id/version, library versions, input digest, resolved parameters, sample accounting, tables, estimates, interpretation, assumptions, limitations and environment fingerprint.

**Exactness:** every row of the snapshot is read; nothing is sampled. Inputs above 20,000,000 rows are refused with `too_many_rows` (filter or aggregate first).
**Undefined values** are `null` together with a reason (the `undefined` table for `desc.summary`, `undefined_reason` on estimates). They are never replaced by 0.

## `desc.summary` v1 — summary statistics

Implementation: `stats/descriptive.py` (frame method) and `stats/numeric.py` (pure functions).

| Option | Values | Meaning |
|---|---|---|
| `variables` | 1–50 numeric columns, optional declared `scale` | Interval or ratio only. A column declared ordinal or nominal is refused; use `desc.frequency` instead. |
| `group_by` | 0–3 string/integer/boolean/date columns | NULL keys form their own group. At most 500 groups. |
| `weight`, `weight_type` | numeric column; `frequency` (default) or `analytic` | See below. Negative weights, and non-integer frequency weights, are rejected. Rows with a NULL, non-finite or zero weight are excluded and counted. |
| `convention` | `sample` (default) or `population` | Which denominator and shape estimator to use; see below. |
| `quantile_method` | `linear` (type 7), `hazen` (5), `weibull` (6), `median_unbiased` (8) | Hyndman & Fan (1996). Names match `numpy.quantile`. |
| `quantiles`, `ci_level` | up to 20 probabilities; default 0.95 | |

**Definitions** (finite values only; NULL and NaN/±inf are counted separately as `n_missing` and `n_nonfinite`):

| Statistic | `sample` convention | `population` convention |
|---|---|---|
| variance | Σ(x − x̄)² / (N − 1); undefined for N < 2 | Σ(x − x̄)² / N |
| skewness | adjusted Fisher–Pearson G1 = g1·√(N(N−1))/(N−2); undefined for N < 3 | g1 = m3 / m2^1.5 |
| excess kurtosis | G2 = ((N+1)g2 + 6)(N−1)/((N−2)(N−3)); undefined for N < 4 | g2 = m4 / m2² − 3 |
| SE and CI of the mean | s/√N with a Student-t interval on N − 1 df | not reported: the data are declared to be the whole population |

Both shape statistics are undefined when the variance is zero.

Further definitions:
- **MAD** is the raw median absolute deviation from the median. It is not scaled; multiply by 1.4826 for a normal-consistent estimate.
- **CV** = SD / mean. It is defined only for ratio-scale variables with a positive mean.
- **Units:** mean, SD, quantiles and range carry the column's declared unit; variance carries the squared unit.
- **Moments** use corrected two-pass float64 sums (Chan, Golub & LeVeque 1983).

**Weights:**
- **`frequency`** weights are replication counts. Every statistic equals that of the expanded data (N = Σw), and quantiles are evaluated on the virtual expanded sample.
- **`analytic`** (reliability) weights give the mean Σwx/Σw. The `sample` variance is Σw(x−x̄)²/(V1 − V2/V1), N is the row count, and n_eff = V1²/V2.
- With analytic weights, quantiles, shape, SE and CI are undefined, because they need a survey design. Survey-design estimation is not implemented.

**Interpretation rules:**
- Descriptive statistics describe this data only.
- Strong skew (|G1| > 1) triggers a note that the median may represent a typical value better than the mean.
- A note is added when more than 5% of values are missing or non-finite.

## `desc.frequency` v1 — frequency table

Implementation: `stats/categorical.py`, using DuckDB `GROUP BY`. Native values are kept exact, including integers above 2^53, decimals and dates.

Row kinds:
- `value`: a valid category.
- `missing`: NULL.
- `non-finite`: NaN, inf or −inf in float columns, labelled `nan` / `inf` / `-inf`.
- `other`: at most 1,000 categories are listed; the rest are summed in one row.

Percentages:
- `percent` is computed over all rows.
- `valid_percent` and the **Wilson score interval** (Wilson 1927) are computed over valid values only. Intervals are unweighted only.
- `cumulative_valid_percent` appears only for ordered scales (ordinal, interval, ratio) sorted by value.

Ordering defaults to count (descending, ties by value) for nominal and binary data, and to value for ordered scales.

An optional **frequency** weight is supported; the validation rules match `desc.summary`.

## `desc.crosstab` v1 — cross-tabulation

Implementation: `stats/categorical.py`.
- **Inputs:** two categorical variables, each with at most 100 levels. Float and decimal variables are refused; bin them first.
- **Missing values:** by default NULL is shown as `(missing)`. With `include_missing=false`, rows with either variable NULL are excluded and counted.
- **Outputs:** a wide `counts` table with margins, and a long `cells` table with row, column and total percentages. A percentage with a zero denominator is null.
- **Scope:** describes association only. The test of independence is a separate inferential method (P3.3).

## `desc.missingness` v1 — missing-data summary

Implementation: `stats/categorical.py`.

Per column, three counts are reported separately and never merged:
- **missing** = SQL NULL;
- **non-finite** = NaN or ±inf (float columns);
- **blank** = empty or whitespace-only strings.

The method also reports:
- **complete cases:** rows with no NULL and no non-finite value in the examined columns;
- **patterns:** the 20 most frequent NULL patterns over the first 30 examined columns.

Placeholder codes such as −999 or "N/A" are not detected. The counts say nothing about *why* data are missing (MCAR, MAR or MNAR).

## `desc.outliers` v1 — outlier screening

Implementation: `stats/descriptive.py`.

| Rule | Flags values… | Default threshold |
|---|---|---|
| `iqr` | outside [Q1 − k·IQR, Q3 + k·IQR] (Tukey 1977); uses the chosen quantile method | k = 1.5 |
| `zscore` | with \|x − x̄\| / s > k | k = 3 |
| `modified_z` | with \|0.6745·(x − median)/MAD\| > k (Iglewicz & Hoaglin 1993) | k = 3.5 |

- **Undefined cases:** with MAD = 0 or SD = 0, scores are undefined and the flagged count is `null`. They are not reported as "no outliers".
- **Flagged rows:** listed with their 1-based snapshot position, value, side and score, most extreme first. The list is capped at 200 rows; the count is exact.
- **Nothing is removed.** Flags are candidates for review, not errors.
- **z-scores** are subject to masking, because outliers inflate the SD.

## Verification (`tests/stats/`, `tests/integration/test_api_analysis.py`)

| Check | Evidence |
|---|---|
| NIST StRD univariate certified mean and SD (9 datasets) | `test_nist_univariate_certified_values`. Measured LRE (correct significant digits): mean ≥ 15 on all datasets. SD ≥ 13.1 on lower/average difficulty; NumAcc3 9.46 and NumAcc4 8.25 (limited by the float64 representation of 9-digit inputs). Thresholds (at least one digit below the lowest observation, since CPU-specific SIMD paths change the last digits): mean ≥ 14; SD ≥ 12.0, or ≥ 8.4 / ≥ 7.2 for NumAcc3 / NumAcc4. |
| Hand calculations (tolerance 1e-12 relative) | `test_hand_calculated_summary`, `test_iqr_fences_hand_calculated`, frequency/crosstab/missingness counts, API grouped means of `orders.csv` |
| Cross-library (tolerance 1e-9 relative) | skewness/kurtosis vs `scipy.stats` (both conventions); quantiles vs `numpy.quantile` (4 methods); Wilson vs `statsmodels.proportion_confint`; analytic-weight mean vs `statsmodels DescrStatsW` |
| Property tests (Hypothesis) | frequency-weighted quantiles and moments equal the expanded data; variance is non-negative and shift-invariant |
| Undefined and edge cases | n = 1, constant data, non-positive mean (CV), interval scale (no CV), NULL vs NaN vs inf, zero weights, NULL groups, large integers, NaN categories, MAD = 0 |
| Errors | negative or fractional weights, non-numeric or ordinal variables, unknown column or method, invalid config, too many groups or levels |
| Interface parity | `test_analysis_run_end_to_end_and_parity`: API runner, CLI and workflow node envelopes are identical apart from timing and run ids |

Floating-point results are not claimed to be byte-identical across platforms or library versions; tests use the tolerances above.

## References

- Hyndman & Fan (1996), *The American Statistician* 50(4).
- Joanes & Gill (1998), *JRSS D* 47(1).
- Chan, Golub & LeVeque (1983), *The American Statistician* 37(3).
- Wilson (1927), *JASA* 22.
- Tukey (1977), *Exploratory Data Analysis*.
- Iglewicz & Hoaglin (1993).
- Little & Rubin (2019).
- Agresti (2013).
- NIST StRD: https://www.itl.nist.gov/div898/strd/
