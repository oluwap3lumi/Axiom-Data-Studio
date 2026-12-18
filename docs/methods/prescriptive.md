# Prescriptive analytics (P6): Decision Lab

Code is in `packages/engine/src/axiom_engine/optimization/` and `contracts/optimization.py`. The API routes are in `routes/decisions.py`, and the CLI command is `axiom optimize`. The decision record is [ADR-010](../adr/ADR-010-prescriptive-analytics.md).

## Models

An explicit linear model has these parts:

| Part | Contents |
|---|---|
| Objective | min or max of Σ cᵢxᵢ + constant, with a unit, a description and evidence references |
| Variables | continuous, integer or binary; lower and upper bounds (empty means unbounded); a unit |
| Constraints | Σ aᵢⱼxⱼ (≤, ≥ or =) b, with a unit, a description and evidence references |

The modeller also states assumptions as text. Names are identifiers, and references to unknown variables are refused.

| Template | Model it writes |
|---|---|
| Resource allocation | max Σ value·x subject to Σ use·x ≤ capacity for each resource; optional maximum and whole units per activity |
| Transportation | min Σ cost·x over the given routes; supply ≤ capacity; demand ≥ (or =) requirement; an unreachable destination is refused |
| Shift scheduling | binary worker×shift assignments; min Σ rate; cover each shift; at most k shifts per worker; unavailable pairs fixed to 0 |

## Solving

| Item | Rule |
|---|---|
| Solver | HiGHS via SciPy: `linprog` for LPs (gives duals), `milp` when any variable is integer or binary |
| Limits | Time limit (default 30 s, at most 600 s) and relative MIP gap (default 1e-4) |
| Statuses | **optimal**: proven. **feasible**: the limit was reached with an incumbent, reported with the best bound and gap. **time_limit**: no solution found in time. **infeasible**, **unbounded**, **error**. "Infeasible or unbounded" is resolved by a separate feasibility solve. |
| Independent check | Every returned vector is re-checked against each constraint (scaled violation ≤ 1e-6·(1+\|rhs\|)), each bound and integrality. A failure means status `error` and no decision is shown. |
| Reported | Decision values, units and objective contributions. Per constraint: used amount, limit, slack, binding flag and violation. LP only: shadow prices (objective change per unit increase of the right-hand side, valid for small changes) and reduced costs. Also runtime, solver version and node count. |

**Sweeps** re-solve the model for each value of one number, such as a budget. **Scenarios** are named sets of changes, compared with the base model in one run.

## Monte Carlo

| Item | Rule |
|---|---|
| Inputs | An objective coefficient, constraint coefficient, right-hand side or bound, each with a distribution: normal (mean, SD), lognormal (μ, σ of log), uniform (low, high), triangular (low, mode, high) or fixed |
| Dependence | Optional correlation matrix through a Gaussian copula. It must be symmetric with a unit diagonal and positive definite. Achieved rank correlations are reported. |
| Random numbers | NumPy PCG64 with a recorded seed: the same seed gives the same result in the same environment |
| evaluate | The decision is fixed at the base optimum. Reports the objective distribution (mean with Monte Carlo SE, SD, 5th/50th/95th percentiles) and, for each constraint, the probability of violation with a Wilson 95 % interval. Sensitivity is the Spearman correlation of each input with the objective. |
| reoptimize | Solves every draw (at most 1,000). Reports the distribution of the optimal value and the counts of each status. |

## Decision briefs

A brief contains:
- the problem statement;
- the objective and constraints of the recommended model revision;
- assumptions (the model's and the user's);
- the **recommended option**, which must be a checked feasible solve;
- alternatives, which may have any status (infeasible ones show no decision);
- an optional uncertainty run, risks and evidence (checked to exist in the project).

The content is hashed when the brief is created and never changes. A named person approves or rejects it once. A new brief can supersede an approved one. Approval executes nothing.

## Exports

- **Run:** JSON (the full envelope) or CSV, read from the stored result and never re-solved.
- **Brief:** HTML or JSON. The HTML is self-contained with no scripts, and it lists the model revision and hash, run id, solver, environment and content hash.

## Validation (`tests/optimization`, `tests/integration/test_api_decisions.py`)

| P6 gate requirement | Test |
|---|---|
| Known small LP optimum verified independently | Wyndor Glass LP (Hillier & Lieberman): optimum (2, 6), value 36, shadow prices (0, 1.5, 1). Strong duality and complementary slackness are checked from the returned primal and dual values, for it and for 20 random LPs. |
| Integer allocation verified independently | 8-project 0/1 knapsack against brute force over all 256 selections; transportation and scheduling against enumeration |
| Infeasible / unbounded / time limit | LP and MILP infeasible and unbounded cases (including HiGHS's "infeasible or unbounded"). A market-split instance hits the time limit with no incumbent. A deterministic stand-in covers "limit with incumbent", reporting bound and gap. |
| Constraints checked numerically | The independent check rejects a vector that violates a constraint, even when the solver says optimal |
| Reproducible Monte Carlo seed, analytic mean and variance | Same seed gives identical results; a different seed gives different ones. The mean of a linear objective matches within 4 Monte Carlo SEs, the variance within 2 %, including with correlation (var = Σ + 2ρσσ). The violation probability matches Φ((b−μ)/σ) inside its Wilson interval. |
| Budget change acts through the solver | Sweep values 0, 10, 20, 40 and 100 give 0, 15, 30, 50 and 50, each point equal to an independent solve of the changed model. Through the API, a new revision with budget 40 gives 50 while revision 1 still gives 30. Browser test: editing the limit to 40 gives 55. |
| Export scenario and decision report with provenance | CSV and JSON run exports; the brief HTML contains the revision, model hash, run id, approver and content hash |

API and CLI give identical solve results for the same model.
