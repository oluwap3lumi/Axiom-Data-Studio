# ADR-009: Causal analysis without DoWhy (back-door identification on networkx)

- **Status:** accepted (P5A). The owner chose this option on 2026-12-08.
- **Date:** 2026-12-08

## Context

Build.md P5A says to "identify with DoWhy". Checked on 2026-12-08 (PyPI metadata and `uv pip compile`):

- **DoWhy 0.13 and 0.14** require `scipy<=1.15.3` on Python < 3.13. Adopting them would downgrade the whole workspace from SciPy 1.17.1 and invalidate the validated P3 statistics environment (NIST and R reference thresholds).
- **DoWhy 0.12** is the newest release without that pin. It is untested upstream with SciPy 1.17.
- **Every version** adds about 30 transitive dependencies, including numba/llvmlite, cvxpy, matplotlib, causal-learn and Cython.

AGENTS.md asks not to couple libraries unnecessarily and to resolve spec conflicts explicitly. The owner chose option 1 below.

## Decision

1. **Identification is Axiom code on networkx.**
   - networkx 3.6.1 (BSD-3-Clause) ships in a new engine extra, `causal`.
   - The back-door criterion (Pearl 2009, §3.3) is evaluated on the user's DAG with networkx's `is_d_separator` and `find_minimal_d_separator`, on the graph with the treatment's outgoing edges removed and descendants of the treatment excluded.
   - If no observed set qualifies, the result is `not_identified` and no estimate is produced. Front-door and IV identification are not supported, so they are never used implicitly.
   - A user-chosen adjustment set is validated. Descendants, latent variables and sets that leave a back-door path open are refused, and the refusal names the open path, e.g. M-bias `T ← A → C ← B → Y`.
2. **The graph is the user's.**
   - Nodes are dataset columns or declared latent variables.
   - Cycles, self-loops, unknown nodes and observed nodes missing from the dataset are refused.
   - Axiom never infers, edits or certifies the graph.
3. **Explicit assumption confirmation.** `confirmed_assumptions` must list every assumption, or the request is refused (`422 assumptions_not_confirmed`) before anything is queued:
   - ATE: `dag_complete`, `positivity`, `consistency`, `model_specification`.
   - DiD: `parallel_trends`, `no_anticipation`, `stable_composition`, `no_interference`.
4. **Estimators** (statsmodels):
   - **Regression adjustment / g-computation:** OLS of Y on T, centred Z and T × Z, so the T coefficient is the ATE under a correct model; HC3 SE.
   - **IPW:** logistic propensity, Hájek-normalised weights, seeded percentile bootstrap with the propensity refitted in each resample. Optional trimming relabels the estimand as "ATE in the overlap population".
   - **Diagnostics:** overlap (propensity distribution by group, extreme-propensity count), standardised mean differences before and after weighting, and the unadjusted difference labelled as an association.
   - **Refutations:** placebo (permuted) treatment, an added random common cause, and random 80 % subsets. These are robustness checks and are never presented as proof.
   - **Positivity:** if a propensity is essentially 0 or 1, the request is refused (`positivity_violation`).
5. **Difference-in-differences:**
   - Inputs: an explicit treated group value, a time column and a first post period.
   - Model: OLS `Y ~ G + Post + G×Post`, with cluster-robust SE by unit (else HC3); fewer than 30 clusters is flagged.
   - Pre-trend diagnostic: the differential linear trend over pre-periods. A non-significant result is worded as "does not establish parallel trends". Staggered adoption is not supported.
6. **Integration.** Both methods (`causal.ate`, `causal.did`) are registered `StatMethod`s in family `causal`, so they share `run_method`, the runner job, `axiom analyze`, workflow nodes, exports and the result renderer.
   - `StatisticalResult` gains an optional `semantic_status`, so a method can end as `not_identified` without an estimate (backward compatible).
   - A dedicated **Causal** page holds the graph editor (form-based, with an SVG drawing and text alternative), role selection, the assumption checklist and a configuration review.

## Consequences

- SciPy stays at 1.17.1, and only one small dependency is added.
- Axiom owns the identification code. It is validated against textbook graphs (confounder, mediator, M-bias, latent but blockable, latent confounder, collider descendant) and against simulated data with known effects.
- DoWhy's broader identification (front-door, IV, ID algorithm) and refuters are not available. Adding any of them later needs a new ADR, and the SciPy pin must be rechecked.
- The Build.md wording "identify with DoWhy" is superseded by this ADR. The Build.md baseline text is unchanged.
