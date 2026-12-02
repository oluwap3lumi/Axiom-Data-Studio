# Correlation and regression (P3.4): `corr.matrix`, `reg.linear`, `reg.logistic`

Implementation: `stats/correlation.py` and `stats/regression.py`, using SciPy and statsmodels primitives.

## `corr.matrix` v1

Pearson (r), Spearman (ρ) or Kendall (τ_b) for 2–30 variables. Pearson needs interval or ratio data; the rank methods also accept variables declared ordinal.

- **Missing data:** pairwise-complete by default (each pair reports its own n), or listwise.
- **Intervals:** Fisher-z with method-specific standard errors:
  - Pearson: 1/√(n−3);
  - Spearman: √((1 + r²/2)/(n−3)) (Bonett & Wright 2000);
  - Kendall: √(0.437/(n−4)) (Fieller et al. 1957).
- **p-values:** from SciPy.
- **Multiplicity policy is a required decision:** `holm` (default), `bonferroni`, `fdr_bh` or `none`. With `none`, the output states the number of false positives expected under no association.
- **Undefined cases:** a constant variable, or fewer than 3 pairs, gives r = null with a note.
- **Wording:** "Correlation is not causation"; Pearson measures linear association only.

## `reg.linear` v1 (OLS)

| Aspect | Behaviour |
|---|---|
| Predictors | Numeric, optionally with raw polynomial terms (degree ≤ 10); categorical with treatment (dummy) coding against an explicit `reference`, or the first sorted level. Integer columns declared nominal or ordinal are treated as categorical. |
| Missing data | Listwise; exclusions counted per column. |
| Rank | Columns are scaled to unit norm and the rank is tested. A rank-deficient design is **refused**, naming the aliased terms (`rank_deficient`); it is never solved silently. Zero-variance terms and n ≤ p are also refused. |
| Numerical method | With an intercept, numeric predictors are estimated in a centred, power-of-two-scaled basis z = (x − c)/s via QR. Coefficients and covariance are mapped back to the original basis with **exact rational arithmetic** for the intercept/numeric block (up to 41 terms; float arithmetic beyond). Fitted values, residuals, R², F, AIC and BIC are unaffected by the change of basis. Without an intercept the raw basis is used, because centring would change the model. |
| Standard errors | Classic, or HC3 heteroscedasticity-consistent. |
| Output | Coefficient table (estimate, SE, t, p, CI); F test of all slopes; R² and adjusted R² (labelled **uncentred** without an intercept); residual SE; log-likelihood; AIC; BIC; Durbin–Watson; condition number of the unit-scaled raw design. |
| Diagnostics | Jarque–Bera, plus Shapiro–Wilk (n ≤ 5000) on residuals; Breusch–Pagan (recommends HC3 when there is evidence against constant variance); VIFs on the estimation basis (identical to raw VIFs for linear terms; centred for polynomials); Cook's distance and leverage (top 10 rows, counts above 4/n and 2p/n; n ≤ 200,000); residuals-vs-fitted data (deterministic subsample of up to 2000 points). |
| Interpretation | Coefficients are associations conditional on the other predictors, not causal effects. R² is in-sample. Flagged points are never removed. |

**Why the conditioned basis.** On NIST Filip (a degree-10 polynomial), statsmodels' raw-basis solvers fail:
- QR gives coefficient LRE 7.9 and NaN SEs, because the covariance has negative diagonal entries;
- pinv gives no correct digits.

The conditioned basis with exact back-transformation gives coefficient LRE 13.3 and SE LRE 10.4. It also raised Longley SE accuracy from LRE 8.0 to 12.9.

## `reg.logistic` v1

- **Outcome:** a binary outcome with an explicit `event` value. Required unless the column is boolean or 0/1; with more than two values, "non-event = all other values" is stated.
- **Fitting:** statsmodels Logit, Newton–Raphson, at most 100 iterations.
- **Refused situations** (never shown as huge coefficients):
  - perfect or quasi-perfect separation (statsmodels separation warning, or fitted probabilities within 1e-6 of the outcomes) → `separation`;
  - non-convergence → `not_converged`;
  - a single class → `single_class`.
- **Output:**
  - log-odds coefficients with Wald CIs;
  - odds ratios (exponentiated CIs);
  - LR χ² against the intercept-only model;
  - McFadden pseudo-R², AIC and BIC;
  - events per term (warning below 10) and VIFs.
- **Not reported:** classification accuracy. In-sample metrics are not predictive performance; held-out evaluation belongs to P4.

## Verification (`tests/stats/test_regression.py`, 20 tests)

NIST StRD linear least squares, as observed LRE (local Windows machine) vs the minimum asserted in the tests. OpenBLAS selects CPU-specific kernels at run time, so the last ~1–1.5 significant digits vary between machines (Pontius residual SD: 14.6 locally, 13.3 on the Windows CI runner, 13.1 on the Linux runner). Thresholds are therefore set at least one digit below the lowest value observed:

| Dataset | Coefficients | SEs | Residual SD | R² |
|---|---|---|---|---|
| Norris | 12.1 / 11.0 | 13.7 / 12.0 | 13.7 / 12.0 | 15.5 / 14.0 |
| Pontius (quadratic) | 13.3 / 12.0 | 14.6 (13.1 on Linux CI) / 12.0 | 14.6 (13.1 on Linux CI) / 12.0 | 16.0 / 14.0 |
| NoInt1 / NoInt2 (no intercept, uncentred R²) | 14.7 / 15.1 vs 13.0 / 13.5 | 15.7 / 14.9 vs 13.5 / 13.0 | 15.1 / 15.2 vs 13.5 / 13.5 | 15.7 / 16.0 vs 14.0 |
| Filip (degree 10) | 13.3 / 11.5 | 10.4 / 9.0 | 14.9 / 13.0 | 16.0 / 14.0 |
| Longley (6 collinear predictors) | 12.3 / 11.0 | 12.9 / 11.5 | 14.1 / 12.5 | 15.4 / 14.0 |
| Wampler1 (exact fit; certified SDs are 0) | 9.1 / 8.0 | 9.6 / 8.5 | 9.6 / 8.5 | 15.0 / 14.0 |
| Wampler4 | 9.1 / 8.0 | 14.1 / 12.5 | 14.8 / 13.0 | 15.9 / 14.0 |

Further checks:
- **R `lm(mpg ~ wt)`:** coefficients, SEs, R², adjusted R², residual SE and F at R's printed precision.
- **R `glm(am ~ wt, binomial)`:** coefficients, SEs, z, p, deviances and AIC. Also the score equations X'(y − p̂) = 0 at the reported MLE.
- **R `cor.test(mpg, wt)`:** r, CI and p.
- **SciPy:** Spearman and Kendall.
- **Holm adjustment:** recomputed independently.
- **statsmodels:** HC3 SEs (1e-8).
- **Dummy coding:** equals the group means.
- **Refusals and diagnostics:**
  - rank deficiency refused and named;
  - separation refused;
  - event-value errors;
  - VIF > 10 flagged;
  - the gross outlier is the top Cook's-distance row (correct row number);
  - Breusch–Pagan detects heteroscedasticity;
  - listwise exclusions counted;
  - pairwise vs listwise n;
  - constant variable → undefined.

**Scheduled, not implemented:**
- interactions and splines;
- profile-likelihood intervals and Firth (penalised) logistic regression;
- multinomial and ordinal logistic models;
- clustered or panel standard errors;
- partial correlation.
