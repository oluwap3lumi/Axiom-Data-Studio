# Inferential methods (P3.3)

Implementation: `stats/inference.py` (t-tests, rank tests, ANOVA family), `stats/contingency.py` (χ², Fisher), `stats/resampling.py` (bootstrap, permutation, multiplicity) and `stats/power.py`. All computation calls SciPy 1.17 and statsmodels 0.15; Axiom code handles design validation, missing data, result assembly and wording.

## Common contract and integrity rules

- **Explicit design.** Paired (`test.t_paired`, `test.wilcoxon`) and independent (`test.t_independent`, `test.mann_whitney`, …) designs are separate methods.
- **Explicit groups.** Two-group tests take the two group values explicitly. If none are given, the column must have exactly two values; otherwise the method returns `wrong_group_count`.
- **Explicit parameters.** `alternative` (`two-sided` / `less` / `greater`), `alpha` and `ci_level` are part of the recorded configuration.
- **Scales.** Parametric tests need interval or ratio outcomes. Rank tests also accept outcomes declared ordinal. Scales are declared, never guessed.
- **Every result reports:**
  - the hypotheses (H0/H1 text and tail);
  - the test statistic, df where applicable, the p-value, and whether the p-value is exact;
  - effect sizes with their definitions, and intervals where supported;
  - assumption checks;
  - sample accounting: rows, rows used, and exclusions with reasons.
- **Undefined statistics** (n too small, zero variance, empty groups) are `null` with an `undefined_reason`. They are never 0.
- **Assumption checks** report evidence (`no_evidence_against` / `evidence_against` / `not_assessed`) and never "confirm" an assumption. Any `evidence_against` sets the envelope status to `assumption_warning`. A check is a diagnostic; it does not decide or swap the method.
- **Wording.**
  - p ≥ α: "do not provide sufficient evidence against H0 … not evidence that H0 is true".
  - p < α: "evidence against H0. Significance does not measure the size or importance of an effect".
  - No automated significance fishing: each run is one pre-configured test.

## Methods

| Method | Statistic | Effect size (definition) | Interval | Assumption diagnostics |
|---|---|---|---|---|
| `test.t_one_sample` | t, df = n − 1 | Cohen's d = (x̄ − μ0)/s; Hedges' g = d·J | mean − μ0: Student t (one-sided intervals match the alternative); d and g: noncentral-t inversion | Shapiro–Wilk (n ≤ 5000), Q–Q data |
| `test.t_paired` | t on differences | Cohen's d_z = mean difference / SD of differences; Hedges' g | as above | Shapiro–Wilk on differences; declared units must match |
| `test.t_independent` | **Welch's t (default)** with Welch–Satterthwaite df, or Student's t | Cohen's d (pooled SD); Hedges' g | mean difference: Welch or Student t; d: noncentral t | Shapiro–Wilk per group; Brown–Forsythe |
| `test.mann_whitney` | U₁ (first group); exact or normal approximation with tie and continuity correction (SciPy `auto`) | probability of superiority U₁/(n₁n₂); rank-biserial r = 2·PS − 1 | — | Not a test of medians unless the shapes are equal (stated) |
| `test.wilcoxon` | W = T⁺; zero differences dropped (`wilcox`) or ranked (`pratt`), and reported | matched-pairs rank-biserial (T⁺ − T⁻)/(T⁺ + T⁻) | — | Symmetry (stated, not assessable) |
| `test.anova_oneway` | F (classic) or Welch F (statsmodels) | η² (descriptive), ω² | Tukey HSD simultaneous intervals | Shapiro–Wilk on residuals; Brown–Forsythe |
| `test.kruskal` | H (tie-corrected), df = k − 1 | ε² = H/(n − 1) | — | — |
| `test.chi_square` | Pearson χ² (Yates correction optional, 2×2 only) | Cramér's V; bias-corrected V (Bergsma) | — | Cochran's rule on expected counts (recommends Fisher or combining categories); adjusted standardized residuals |
| `test.fisher_exact` | exact p (2×2) | sample OR; conditional MLE OR | exact conditional CI | Fixed margins (stated) |
| `test.bootstrap_ci` | — | — | seeded BCa / percentile / basic interval for a mean, median or SD, or a two-group difference | Independence (stated) |
| `test.permutation` | mean or median difference; exact enumeration when C(n, n₁) ≤ resamples, otherwise seeded Monte Carlo | — | — | Exchangeability (stated) |
| `test.p_adjust` | adjusted p-values for a family of tests | — | — | Family pre-specified (stated) |

Further details:
- **Hedges' J** = Γ(df/2) / (√(df/2)·Γ((df−1)/2)), the exact small-sample correction.
- **Noncentral-t intervals** (Cumming & Finch 2001) start the bracket at the observed t and expand outwards only as far as needed, because SciPy's `nct.cdf` returns NaN far in the tails.
- **Post-hoc comparisons** (when k ≥ 3):
  - `tukey` (equal variances) uses `scipy.stats.tukey_hsd`, with family-wise adjusted p-values and simultaneous intervals;
  - `pairwise_welch_holm` runs Welch t-tests with Holm adjustment;
  - Kruskal–Wallis uses pairwise Mann–Whitney with Holm adjustment.
- **Multiplicity corrections** (statsmodels `multipletests`): Bonferroni, Holm, Hochberg, Šidák and Holm–Šidák control the family-wise error rate; Benjamini–Hochberg and Benjamini–Yekutieli control the false discovery rate.
- **Resampling:**
  - The seed is an explicit configuration value, stored in the envelope's `provenance.seed`. The same seed, data and library versions reproduce the result exactly.
  - Work is bounded to 2·10⁹ observation-resamples, and computation is batched at about 200 MB per batch.

## Power and sample size (`POST /api/v1/power-analysis`, `axiom power`)

Solves for one of n, power or effect size given the other two. Tests: one-sample/paired t, two-sample t (with group ratio), two proportions (Cohen's h on the arcsine scale; normal approximation) and one-way ANOVA (Cohen's f).

- Sample sizes are **rounded up**. For ANOVA, `n_total` is the balanced total (per-group size × k).
- A power curve is returned.
- The response states that power depends on the assumed effect size, and that post-hoc ("observed") power is not informative.

## Verification (`tests/stats/test_inference.py`, 38 tests; API tests in `tests/integration/test_api_analysis.py`)

| Reference | Checked |
|---|---|
| R `t.test` on Student's sleep data | paired t = −4.0621, df 9, p 0.002833, CI [−2.4598858, −0.7001142]; Welch t = −1.8608, df 17.776, p 0.07939, CI [−3.3654832, 0.2054832] |
| R `wilcox.test` (sleep) | W = 25.5, p 0.06933; signed-rank V = 0 |
| R `aov` / `TukeyHSD` / `kruskal.test` (PlantGrowth) | F(2, 27) = 4.846, p 0.01591; Tukey adjusted p 0.0120064 / 0.3908711 / 0.1979960; H = 7.9882, p 0.01842 |
| R `chisq.test` (Agresti, party by gender) | χ² = 30.07, df 2, p 2.954e−07; adjusted residual 4.50 |
| R `fisher.test` (tea tasting) | p 0.4857; conditional MLE OR 6.408309 (6 digits, the limit of R's uniroot tolerance) |
| Definitions (Fisher interval) | E[X; OR̂] = observed count; tail probabilities at the bounds = 0.025 (SciPy `nchypergeom_fisher`) |
| R `p.adjust` | Holm, BH and Bonferroni on (.01, …, .05) |
| statsmodels (independent implementation) | Welch and pooled t, df and Welch CI to 1e-10; Welch ANOVA |
| NIST StRD ANOVA | Minimum LRE for F and both sums of squares, set at least one digit below the lowest observation: 14.0 (SmLs01/03), 12.0 (SiRstv), 9.0 (SmLs04, AtmWtAg), 3.0 (SmLs07: 13-significant-digit inputs, where float64 spacing at 10¹² is 1.2·10⁻⁴). Observed LREs: 15.2–15.9, 13.1–14.0, 10.1–10.9, 4.0–4.4. |
| G*Power 3.1 | n = 64 per group (two-sample d = 0.5), 34 (one-sample), balanced total 180 (ANOVA f = 0.25, k = 4) |
| Hand calculation | one-sample t, one-sided interval, p from the t distribution |
| Exact permutation | 1–3 vs 4–6: p = 2/20 |
| Seeded bootstrap | identical with the same seed; different with a different seed; sanity check against the t-interval width |
| Errors | wrong group count, unknown group, ordinal outcome refused by parametric tests but accepted by rank tests, continuous χ² input, non-2×2 Fisher, resampling bound, invalid p-values, invalid power requests |

**Not in P3.3** (scheduled):
- factorial and repeated-measures ANOVA;
- trend tests for ordinal tables;
- Hodges–Lehmann intervals;
- Dunn's test;
- block bootstrap for dependent data.
