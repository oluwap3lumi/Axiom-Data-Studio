# Diagnostic methods (P3.2): metric contract, `diag.kpi_trend`, `diag.breakdown`, `diag.variance`, `diag.anomaly`

Implementation: `packages/engine/src/axiom_engine/stats/metrics.py` (metric contract and SQL) and `stats/diagnostic.py`. Like every registered method, these run through `run_method` (API runner, CLI, workflow nodes `analysis.diag.*`).

## Metric (KPI) contract — `MetricSpec`

A metric is always declared explicitly; Axiom never infers what a KPI means.

| Field | Meaning |
|---|---|
| `name` | Display name. |
| `kind` | `sum`, `count`, `count_distinct`, `mean` or `ratio`. |
| `column` | Required for `sum`, `mean` and `count_distinct`; optional for `count` (`count` without a column counts rows). |
| `numerator`, `denominator` | Required for `ratio`. Each is an aggregate (`sum`, `count` or `count_distinct` of a column) with its own filters, e.g. conversion = count(status = converted) / count(*). |
| `filters` | Typed predicates defining the rows the metric is computed over. Same validated predicates as the Filter node; values are type-checked, so there is no SQL injection or silent coercion. |
| `unit` | Declared unit. Defaults: the column unit for `sum`/`mean`; `count` for counts. |
| `proportion` | For a ratio of a subset to its total (0–1). Changes are then also reported in **percentage points**. |
| `direction` | `higher_is_better`, `lower_is_better` or `neutral`. Recorded for display; it never changes any computation. |

Every metric reduces to numerator / denominator:

| `kind` | Numerator | Denominator | Additive? |
|---|---|---|---|
| `sum` | Σ column | — | yes |
| `count` | rows, or non-null values of the column | — | yes |
| `count_distinct` | distinct non-null values | — | **no** |
| `mean` | Σ column | count of finite values | no (ratio) |
| `ratio` | numerator aggregate | denominator aggregate | no (ratio) |

**Exactness:**
- DuckDB aggregates sums of INTEGER and DECIMAL columns, and all counts, exactly. Axiom then keeps them as Python `Decimal`, so additive decompositions reconcile with residual **exactly 0**.
- FLOAT sums are float64, and non-finite values are excluded from sums.
- Ratios are computed from the exact totals.
- A zero denominator gives an **undefined** value (`null` + "denominator is 0"), never 0.
- Exact decimal values are returned as strings when they are not integral.

**Change measures:**
- Absolute change: new − old.
- Percentage change: 100·(new − old)/|old|. **Undefined when old = 0.**
- Percentage-point change: 100·(new − old), for proportions only.

  Example: 10% → 12% is +2 pp and +20%.

## `diag.kpi_trend` v1

The metric per `day` / `week` (ISO, Monday start) / `month` / `quarter` / `year`. An optional `[start, end)` range is supported.

| Behaviour | Detail |
|---|---|
| Empty periods | Listed explicitly with `n_rows = 0` and an **undefined** value; never shown as 0. |
| NULL time values | Excluded and counted. |
| Latest period | Flagged as possibly incomplete when the data stop before the end of the period. |
| Time zones | `TIMESTAMP_TZ` columns use UTC periods. Business-time-zone bucketing is not implemented. |
| Limits | At most 1,000 periods. |

## `diag.breakdown` v1 (drill-down, shares, Pareto)

The metric by one or two dimensions, sorted by value. NULL dimension values form their own segment, so the segments always reconcile.

- **Shares:**
  - additive metrics: each segment's share of the total;
  - ratio metrics: share of the numerator and share of the denominator;
  - distinct counts: no shares, because they are non-additive (stated in the output).
- **Pareto:** the cumulative share, and the number of segments needed to reach `pareto_threshold` (default 80%). Computed only when every segment value is non-negative.
- **Top N:** segments beyond `top_n` are combined into one `other` row, which keeps the reconciliation intact.
- **Reconciliation:** the sum of segment numerators (and denominators) is checked against the total and reported as an assumption check.
- **Drill-down:** re-run with the parent segment added to the metric's `filters`.

## `diag.variance` v1 (variance and contribution analysis)

Compares two **explicitly defined** row sets, `baseline` and `comparison` (typed predicates, e.g. two date ranges, or two groups), by a dimension. Rows that match both sets are counted in both, and this is stated.

- **Additive metrics:** contribution of a segment = comparison − baseline. A segment absent from one set contributes its full value.
- **Ratio metrics:** symmetric two-factor decomposition (Kitagawa 1955; midpoint weights) of R = Σᵢ wᵢ rᵢ, where wᵢ is the segment's share of the denominator and rᵢ its ratio:
  - rate effect: Δrᵢ · (wᵢ⁰ + wᵢ¹)/2;
  - mix effect: Δwᵢ · (rᵢ⁰ + rᵢ¹)/2.

  The two effects sum exactly to ΔR, with no interaction residual. A segment present in only one set keeps its ratio from the set where it exists, so its effect is entirely mix.
- **Reconciliation:** the sum of contributions vs the total change.
  - Checked exactly (residual 0) for additive DECIMAL/INTEGER/count metrics, and within 1e-9 relative for float or ratio metrics.
  - A failure sets the check to `violated` and the envelope status to `assumption_warning`.
- **Refused:** `count_distinct`, because distinct counts are not additive (`non_additive_metric`).
- **Interpretation:** "Contribution describes where a change occurred; it does not establish why."

## `diag.anomaly` v1 (screening)

For each period, the value is compared with the **trailing** `window` periods only (no future data):
- score = (value − median) / scale, with scale = 1.4826·MAD;
- if MAD = 0, scale = 1.2533·mean absolute deviation (Iglewicz & Hoaglin);
- if both are 0, any departure is flagged with an undefined score.

A period is flagged when |score| > `threshold` (default 3.5). The first `window` periods are "not assessed", and periods with undefined values are skipped. There is no seasonality model: seasonal series produce false flags (documented assumption). A flag marks a period for investigation, not a cause or an error.

## Verification (`tests/stats/test_diagnostic.py`)

| Check | Evidence |
|---|---|
| Hand-calculated trend | Monthly revenue 180 → 220 (+40, +22.2%), an explicit empty March, NULL dates excluded, the incomplete-period flag, proportion pp change |
| Breakdown | North 350 / South 140 of 490; shares, Pareto and exact reconciliation (residual 0); drill-down; top-N `other` row still sums to 490 |
| Additive variance | North −30, South +70, total +40, residual exactly 0 |
| Ratio variance | Rate and mix effects hand-calculated (−32.5 / 22.5 / 13.33 / 10) and reconciled |
| Property test (Hypothesis) | Random segments and values: rate + mix effects equal the change in the mean computed independently with NumPy |
| Anomaly | Score equals an independent NumPy calculation; only past data used; constant-history case |
| Errors | Distinct-count decomposition, non-temporal time column, non-numeric sum, missing ratio parts, unknown filter column, invalid filter value |
| Zero denominator | Undefined with a reason, not 0 |
