# ADR-010: Prescriptive analytics with HiGHS via SciPy, explicit models and decision briefs

- **Status:** accepted (P6)
- **Date:** 2026-12-18

## Context

P6 needs LP/MILP solving with honest solver statuses, scenario and Monte Carlo analysis, and decision briefs (Build.md P6). Build.md suggests "SciPy linprog/milp, OR-Tools or approved solver adapter".

## Decision

1. **Solver: HiGHS through SciPy 1.17.1** (`linprog(method="highs")`, `milp`). It is already a dependency (BSD-3-Clause; HiGHS is MIT). There is no new dependency. OR-Tools, Pyomo and PuLP are not adopted: they would add a large native package and are not needed for linear and mixed-integer models of this size.
2. **Explicit models.** An `OptimizationModel` is data: named variables (continuous, integer or binary, with bounds and units), a linear objective (min or max) and linear constraints with units and optional evidence references. Nothing is parsed or evaluated from text.
   - **Templates** (resource allocation, transportation, shift scheduling) only *write* such a model. Its preview is shown before it is stored.
   - **Evidence references** must exist in the same project.
3. **Honest statuses.**
   - The statuses are: `optimal`, `feasible` (limit reached with an incumbent; the objective, best bound and relative gap are reported), `time_limit` (no solution found), `infeasible`, `unbounded` and `error`.
   - When HiGHS reports "infeasible or unbounded", a separate feasibility solve decides which applies.
4. **Independent check.** Every returned vector is re-evaluated by Axiom: each constraint (scaled by 1 + |rhs|), each bound and integrality (integers snapped within 1e-6).
   - A vector that fails the check is not recommended (status `error`).
   - Only `optimal` and checked `feasible` results carry a decision (`recommendation_allowed`).
5. **Sensitivity.**
   - **LP:** shadow prices and reduced costs from HiGHS, in the model's sense, with a note that they hold only for small changes.
   - **MILP:** duals are not reported; **sweeps** re-solve the changed model at each point.
   - **Scenarios:** named sets of changes, each solved against the base model.
6. **Monte Carlo.**
   - **Inputs:** uncertain objective coefficients, constraint coefficients, right-hand sides or bounds, each with an explicit distribution (normal, lognormal, uniform, triangular or fixed).
   - **Dependence:** an optional correlation matrix applied through a Gaussian copula. Inconsistent matrices are refused, and the achieved rank correlations are reported.
   - **Random numbers:** PCG64 with a recorded seed.
   - **Modes:** `evaluate` fixes the base optimum and gives the outcome distribution and the probability that each constraint is violated (Wilson interval). `reoptimize` re-solves each draw (at most 1,000 draws) and counts statuses.
   - Results are described as consequences of the stated assumptions, not as forecasts.
7. **Immutability and provenance.**
   - Every edit to a model creates a new revision with the SHA-256 of its canonical JSON. Saving from an outdated revision is refused.
   - Runs execute in the job runner on a pinned revision; the runner re-checks the hash.
   - Each run envelope records the revision, hash, settings, solver, environment and seed. Exports read only the stored envelope.
8. **Decision briefs.**
   - A brief's content is frozen at creation, with its hash recorded.
   - The recommendation must be a solve run that passed the independent check; infeasible runs may appear only as alternatives.
   - A named person approves or rejects a brief once. Changes require a new brief that supersedes the old one, which is marked superseded when the new one is approved.
   - Approval executes nothing. The HTML export has no scripts and lists the provenance.

## Consequences

- Only linear and mixed-integer linear models are supported. Quadratic, nonlinear and stochastic programming are out of scope.
- HiGHS sometimes finds an incumbent at the time limit and sometimes none. Both outcomes are tested, the incumbent case through a deterministic stand-in for the solver result.
- Large models are bounded: 5,000 variables, 5,000 constraints and 600 s per solve.
