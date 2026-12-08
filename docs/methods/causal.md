# Causal analysis (P5A)

Code lives in `packages/engine/src/axiom_engine/causal/`. The decision record is [ADR-009](../adr/ADR-009-causal-analysis.md).

Both methods are registry methods, run through the shared `run_method`: API runner, `axiom analyze`, workflow nodes and the **Causal** page.

## `causal.ate`: average treatment effect by back-door adjustment

| Step | Rule |
|---|---|
| Graph | User-authored DAG. Nodes are dataset columns (observed) or declared latent variables. Cycles, self-loops, duplicate or unknown edges, and observed nodes that are not columns are refused. |
| Assumptions | All four must be confirmed: `dag_complete`, `positivity`, `consistency`, `model_specification`. Otherwise the request is refused with `assumptions_not_confirmed` (HTTP 422) before queueing. |
| Identification | Back-door criterion on the graph with the treatment's outgoing edges removed. Candidates are observed non-descendants of the treatment. A minimal d-separator is found with networkx. If none exists, the status is `not_identified`: the ATE is null with the reason and the unblockable path, and no tests are run. |
| User-chosen set | Checked rather than trusted. Descendants (mediators and their effects), latent nodes, and sets leaving a back-door path open (for example a collider in M-bias) are refused with the open path. If a valid set exists, the refusal suggests it. |
| Treatment | Binary, with explicit treated and control values. Any other value is refused with `treatment_not_binary`, never silently dropped. Boolean columns use `true`/`false`; the Causal page pre-fills these. |
| Missing data | Complete cases on treatment, outcome and the adjustment set; excluded rows are counted. |
| Regression | OLS of `Y ~ T + Zc + T·Zc` (Zc are the centred adjustment covariates, with categorical ones one-hot coded and the first level dropped). The T coefficient is the ATE when the model is correct, including with heterogeneous effects that are linear in Z. Uses HC3 standard errors and a normal interval. Collinear covariates are refused. |
| IPW | Logistic propensity on Z. Hájek-normalised weights: Σ T·Y/e ÷ Σ T/e − Σ (1−T)·Y/(1−e) ÷ Σ (1−T)/(1−e). The interval is a seeded percentile bootstrap that refits the propensity each time; fewer than 90 % successful resamples ⇒ refused. Optional `trim = (low, high)` keeps units with low ≤ e ≤ high and relabels the estimand "ATE (overlap population)". |
| Overlap | Propensity quantiles by group. Units with e < 0.01 or e > 0.99 trigger an `evidence_against` positivity check. A propensity within 1e-6 of 0 or 1 ⇒ `positivity_violation` refusal. |
| Balance | Standardised mean differences per covariate, raw and inverse-probability weighted. Under IPW, a weighted \|SMD\| > 0.1 is flagged. Shown as a balance chart. |
| Refutations | Placebo (permuted) treatment, expected ≈ 0. A random common cause added, expected to leave the estimate unchanged. Ten random 80 % subsets, giving a range. These are robustness checks, not proof. |
| Reported alongside | The unadjusted difference in means, labelled "association, not causal". |

## `causal.did`: difference-in-differences

| Step | Rule |
|---|---|
| Design | Explicit inputs: outcome, group column with the treated value, period column (date, timestamp or number), first post period, and an optional unit column. |
| Assumptions | All four must be confirmed: `parallel_trends`, `no_anticipation`, `stable_composition`, `no_interference`. |
| Estimate | OLS of `Y ~ G + Post + G·Post`; δ = (treated post − pre) − (comparison post − pre). Uses cluster-robust SE by unit when a unit column is given, otherwise HC3. Fewer than 30 clusters is flagged. Every group×period cell must be non-empty (`did_cells_empty`). |
| Pre-trends | With at least 2 pre-periods: the differential linear trend `Y ~ G + t + G·t` on pre-periods. Significant ⇒ `evidence_against` (status `assumption_warning`). Non-significant ⇒ "does not establish parallel trends". With fewer than 2 pre-periods the check is `not_assessed`. A means-by-period chart is shown. |
| Not supported | Staggered adoption (heterogeneous timing), synthetic control, wild-cluster bootstrap. |

## Validation (`tests/causal/test_causal.py`)

Tolerances were declared before running: |estimate − truth| < 0.15, and the 95 % interval contains the truth (n = 5000). For DiD, |δ − 3| < 0.2 on 200 units × 6 periods.

| Test | Result |
|---|---|
| Confounded data (true ATE 2; naive contrast biased upwards by more than 0.8) | regression and IPW recover 2; balance after weighting has \|SMD\| < 0.1; the placebo estimate is ≈ 0 |
| Heterogeneous effect (2 + z, with E[z] = 0) | regression (g-computation) recovers 2 |
| Randomised fixture | empty adjustment set; recovers 1 |
| Mediated effect (total effect 1 + 2 × 0.5 = 2) | adjusting only for the confounder recovers 2; adjusting for the mediator is refused |
| Textbook graphs (confounder, mediator, M-bias, latent but blockable, latent confounder, collider descendant) | expected adjustment sets or `not_identified` |
| Latent confounder | `not_identified` with path `treated ← U → y`; no estimate, no tests |
| DiD with a known effect of 3 | recovered; δ equals the 2×2 difference of means to 1e-10; no pre-trend flag |
| DiD with differential pre-trends | flagged (`assumption_warning`) |
| Refusals | unconfirmed assumptions, unknown observed node, cycle, non-binary treatment, invalid options, empty DiD cells, malformed post start |

Browser test (`e2e/p5a-causal.spec.ts`): author the graph → confirm the assumptions → review → the estimate lies within 0.2 of the truth. Then adding a latent confounder makes the result `not identified`, with the open path shown.
