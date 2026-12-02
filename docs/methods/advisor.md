# Statistical Method Advisor, Statistical Lab and exports (P3.5)

## Advisor (`stats/advisor.py`, rules `advisor-rules/1`)

`POST /api/v1/dataset-versions/{id}/advisor` (goals and roles: `GET /api/v1/stat-advisor/goals`).

- **No LLM; never executes.** A fixed rule table maps the inputs to ranked recommendations, each with:
  - a prefilled configuration;
  - the rules that fired (rationale);
  - the assumptions to check in the result;
  - caveats.

  The inputs are the goal, the variable roles, their **declared** measurement scales, and a few structural facts read from the snapshot. Nothing runs until the user reviews the configuration and assumptions and presses Run.
- **Facts used:**
  - row count;
  - outcome non-null and distinct counts;
  - number of groups and the smallest group size;
  - table shape and expected counts (association);
  - the two outcome values and the minority class (binary prediction).
- **Not used:** normality or equal-variance pre-tests. Choosing a test based on a preliminary test of the same data distorts error rates. Robust defaults (Welch) are recommended instead, and diagnostics are reported with the result.

| Goal | Condition | Primary | Alternatives |
|---|---|---|---|
| describe | interval/ratio | `desc.summary` | `desc.outliers`, `desc.missingness` |
| describe | nominal/ordinal/binary | `desc.frequency` | `desc.missingness` |
| compare_groups | numeric outcome, 2 groups | `test.t_independent` (Welch) | Mann–Whitney, permutation, bootstrap CI of the difference |
| compare_groups | numeric outcome, ≥ 3 groups | `test.anova_oneway` (Welch + Holm post-hoc) | classic ANOVA + Tukey, Kruskal–Wallis |
| compare_groups | ordinal outcome | Mann–Whitney (2 groups) / Kruskal–Wallis (≥ 3) | — |
| compare_groups | nominal/binary outcome | `test.chi_square` | — |
| compare_paired | — | `test.t_paired` | Wilcoxon signed-rank |
| compare_to_value | — | `test.t_one_sample` | Wilcoxon (one sample), bootstrap CI |
| relationship | both numeric | Pearson (`corr.matrix`) | Spearman, simple linear regression |
| relationship | any ordinal | Spearman | Kendall τ_b |
| predict | binary outcome | `reg.logistic` (event prefilled as the minority value, flagged for confirmation) | — |
| predict | numeric outcome | `reg.linear` | — |
| predict | categorical with > 2 values | refused: multinomial/ordinal models are not implemented | — |
| association | 2×2 with min expected < 1 or > 20% of cells < 5 | `test.fisher_exact` | χ², crosstab |
| association | otherwise | `test.chi_square` | Fisher (2×2), crosstab |
| kpi_trend / anomalies | date column | `diag.kpi_trend` / `diag.anomaly` (metric definition flagged for confirmation) | — |
| kpi_breakdown | dimension | `diag.breakdown` | — |
| missing_data / outliers | — | `desc.missingness` / `desc.outliers` (IQR, modified z) | — |

Further rules:
- More than 50 groups, one group, or a missing role are refused with stable error codes.
- Groups with fewer than 5 observations produce a caveat.

**Verification** (`tests/stats/test_advisor.py`):
- the rules above;
- facts;
- errors;
- **every recommendation for 15 representative requests passes the method's own validation and runs as prefilled**;
- the API returns 422 for missing roles and never creates a job (`tests/integration/test_api_analysis.py`).

## Statistical Lab UI (`/projects/{id}/lab`)

| Step | What happens |
|---|---|
| Data | Dataset (latest immutable version) with row and column counts. |
| Guided | Goal → variable roles (column pickers with types and units) and the declared measurement scale → **Recommend methods** → ranked cards (rationale, checks, caveats). |
| All methods | The registry grouped by family (descriptive / diagnostic / inferential). |
| Review and run | Schema-driven form prefilled by the advisor, with the method's defaults made visible. Assumptions (testable or not), sample requirements, missing-data policy and limitations are shown beside it. **Run analysis** queues an isolated runner job; its status is shown. |
| Result (progressive disclosure) | Interpretation and hypotheses → key results (tests, estimates with intervals, effect sizes with definitions; undefined values shown as "—" with the reason) → assumption checks → charts (histogram, box plot, Q–Q, bars, line with flagged periods, correlation heatmap, residuals vs fitted, contributions) → tables (with CSV download) → data used, assumptions and limitations, provenance and parameters. |
| History | Project analysis results, most recent first; results are immutable. |
| Power & sample size | Two of n, power and effect size → the third, with a power curve and the statement that post-hoc power is not informative. |

Charts are drawn only from bounded chart data stored in the envelope and follow the project chart conventions:
- single series without a legend, one axis per chart, thin marks;
- hover tooltips and theme tokens for light and dark;
- accessible labels, and a table view for every chart.

## Exports and conversion

- **`GET /api/v1/analysis-results/{id}/export?format=…`**:
  - `html`: a self-contained report with no scripts and all text escaped, served with a sandbox CSP;
  - `summary_csv`: tests, estimates and effect sizes;
  - `table_csv&table=<name>`: one result table, spreadsheet-formula neutralised;
  - `json`: the full envelope.

  Exports are derived from the stored envelope, never recomputed.
- **`POST /api/v1/analysis-results/{id}/workflow`** creates a workflow draft that reproduces the analysis:
  - a `dataset.source` node pinned to the same dataset version;
  - an `analysis.<method>` node with the same (resolved) parameters.

  The draft validates, and running it gives the same envelope, as shown by the API/CLI/node parity test.

**E2E** (`apps/web/e2e/p3-lab.spec.ts`):
- The guided journey on Student's sleep data:
  - the advisor recommends Welch and nothing runs;
  - review shows the assumptions;
  - the run gives t = −1.861 and p = 0.0794, matching R;
  - the interpretation does not claim H0 is true;
  - the result appears in history;
  - the HTML export works;
  - "Create workflow" opens the editor with the source and analysis nodes.
- Power: the default two-sample request gives 64 per group (G*Power).
