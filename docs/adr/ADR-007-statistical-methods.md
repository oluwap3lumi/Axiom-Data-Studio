# ADR-007: Statistical method registry, result contract and scientific dependencies

- **Status:** accepted (P3.1); extended in later P3 steps
- **Date:** 2026-12-02

## Decision

1. **Registry.** `axiom_engine.stats.registry` holds built-in `StatMethod` classes, each with a stable `id` and `version`. Each method declares:
   - its family, purpose, variable roles with allowed measurement scales, and a Pydantic config (`extra="forbid"`; its JSON Schema drives the UI);
   - its assumptions (marked as assessable or not), sample requirements, missing-data policy, computation and memory notes, outputs, interpretation rules, limitations, references and implementing library.

   `GET /api/v1/stat-methods` serves this metadata. No user-supplied code or plugin methods are allowed (AGENTS.md).
2. **One execution path.** `run_method(method, snapshot, schema, config, ctx)` parses and validates the config against the schema, computes the result and wraps it in a `StatEnvelope`. Three interfaces call it:
   - the API, through the isolated runner job `analysis.run`;
   - the CLI, through `axiom analyze`;
   - workflow nodes of type `analysis.<id>`, which take a `table` and output `statistical_result`.

   Parity is tested end to end.
3. **Result contract** (`contracts/stats.py`). A `StatisticalResult` holds:
   - `analysis_kind` and `variables` (by role);
   - `sample`: rows, rows used, exclusions with reasons, and the missing policy;
   - `alpha`, `hypotheses`, `tests` (statistic, df, p, adjusted p, exactness), `estimates` (value, SE, CI, method, unit), `effect_sizes` (with definition);
   - `assumption_checks`, whose `finding` is one of `no_evidence_against`, `evidence_against`, `not_assessed` or `violated`, and which never "prove" an assumption;
   - bounded `tables`, `interpretation` and bounded `charts`.

   Fields irrelevant to a method stay empty, and undefined values are `null` with a reason. The envelope status becomes `assumption_warning` when any check finds evidence against an assumption. Interpretation text is generated from the computed values in conservative wording.
4. **Two execution styles.**
   - **Frame methods** (arithmetic: summary, outliers, and later the tests and regressions) load only the requested columns from DuckDB into float64 NumPy arrays (`fetchnumpy`). NULL and NaN/±inf masks are kept separate, grouping keys keep their native values, and row order is preserved.
   - **SQL methods** (frequency, crosstab, missingness) aggregate in DuckDB, so categories keep their exact native values and memory stays independent of the row count.
   - Inputs above `MAX_ROWS` = 20 M rows are refused, never silently sampled.
5. **Scientific dependencies.** These ship in the engine's `stats` extra, which the workspace root installs:

   | Library | Version | License |
   |---|---|---|
   | NumPy | 2.4.6 | BSD-3 |
   | SciPy | 1.17.1 | BSD-3 |
   | statsmodels | 0.15.0 | BSD-3 |
   | pandas | 3.1.2 | BSD-3 |

   Hypothesis 6.170 (MPL-2.0) is a **dev-only** test dependency and is not distributed.

   *Version note:* SciPy 1.18 and NumPy 2.5 require Python ≥ 3.12. Because the project targets Python 3.11 (ADR-003), the lockfile resolves the newest 3.11-compatible releases. Moving to 3.12 is a separate toolchain decision.
6. **Typing.** SciPy, pandas and statsmodels are treated as untyped in mypy (`ignore_missing_imports`). Their third-party stub packages are not adopted: call sites are few, wrapped in typed functions and covered by numerical tests.

## Statistical conventions

These are documented per method in `docs/methods/`:
- sample vs population variance;
- adjusted (G1/G2) vs moment (g1/g2) shape;
- Hyndman–Fan quantile types;
- frequency vs analytic weights;
- Wilson intervals;
- NULL, non-finite and blank values counted as distinct kinds.

Ordinal data are never treated as interval data unless the user declares the scale. Integer columns default to ratio scale, but the user can declare ordinal or nominal.

## Validation policy

Every method needs:
- independent expected values (NIST StRD certified values where available, hand calculations, or a different library's implementation), with explicit tolerances: 1e-12 relative for hand calculations, 1e-9 for cross-library comparisons, LRE thresholds for NIST;
- edge cases and invalid inputs;
- interface parity.

Cross-platform byte-identical floating-point results are not claimed.

## Alternatives considered

- **Computing everything in SQL:** rejected for moment-based statistics. Higher-order moments and quantile variants are less controllable numerically, and the NIST accuracy targets are easier to verify in float64 NumPy.
- **pandas as the in-memory frame:** rejected. Its NA semantics would conflate NULL and NaN, so pandas is used only for `factorize`.
- **pingouin and other wrapper libraries:** not adopted. Results come from SciPy/statsmodels primitives, with Axiom-owned validation.

## Addendum (P3.2–P3.5)

- **Metric contract** (`stats/metrics.py`): diagnostic methods take an explicit `MetricSpec` (sum/count/count_distinct/mean/ratio, typed filters, unit, proportion flag). Additive INTEGER/DECIMAL metrics are aggregated exactly (`Decimal`), so decompositions reconcile with residual 0; reconciliation is an assumption check.
- **Regression numerics**: numeric predictors are estimated in a centred, power-of-two-scaled basis and mapped back with exact rational arithmetic (statsmodels' raw-basis QR returned NaN standard errors on NIST Filip).
- **Accuracy thresholds**: OpenBLAS/NumPy select CPU-specific kernels at run time, so the last ~1–1.5 significant digits differ between machines (observed on CI runners). NIST thresholds are at least one digit below the lowest observed value.
- **Advisor**: deterministic rule table (`advisor-rules/1`), structural facts only, no assumption pre-tests, never executes; documented in `docs/methods/advisor.md`.
- **Power analysis** is data-free and synchronous (`POST /power-analysis`), not a registry method.
- **Exports** derive from the stored envelope only; **result → workflow** creates a draft with a pinned source and the same node configuration.
