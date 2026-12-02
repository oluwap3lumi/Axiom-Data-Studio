# Predictive analytics (P4)

Engine code is in `packages/engine/src/axiom_engine/ml/` and the contracts are in `contracts/ml.py`. The architecture, model-bundle trust model and alternatives considered are in [ADR-008](../adr/ADR-008-predictive-analytics.md).

There is one entry point, `run_training`, called by the runner job `model.train` (API and UI) and by `axiom train`. Parity between the two is tested.

## Common rules (regression, classification)

| Step | Rule |
|---|---|
| Features | `auto`: numeric columns are treated as numeric and everything else as categorical. Declare `categorical` for numeric codes. Dates and timestamps are refused as features; derive explicit numeric features first. |
| Rows | Rows with a missing target, group key or time value are excluded and counted. Missing feature values are imputed **inside the pipeline**. |
| Screening (target-free, all rows) | Constant or all-missing features are excluded. Identifier-like features are excluded unless listed in `keep_flagged`: categorical with ≥ 90 % distinct values (n ≥ 20), or unique, evenly spaced monotonic numbers (row numbers), or unique integers with an id-like name. |
| Leakage screen (training rows only) | A feature equal to the target in ≥ 99 % of rows, or one that alone reaches R² / balanced accuracy ≥ 0.98 (3-fold CV of a depth-4 tree, at most 50 000 seeded rows), is flagged. The status becomes `assumption_warning`. The feature is **not** dropped silently; you decide. |
| Preprocessing | Numeric: median imputation plus a missing indicator, then standardisation (linear models and k-means only). Categorical: missing becomes `(missing)`, then one-hot encoding with at most 50 columns per feature (rarer levels grouped as infrequent; unseen levels become infrequent or all-zero). OLS drops the first level (reference coding) so coefficients are identifiable. |
| Leakage safety | Preprocessing and the estimator form one `Pipeline`. CV clones and refits it per training fold. The final model is fitted on the training split only. A test checks that the fitted imputer median and scaler mean equal **training-row** statistics. |
| Split | `random`, `stratified` (classification), `group` (whole groups on one side; the realised row fraction is reported) or `time` (cut on a time boundary so that `max(train time) < min(test time)`; equal timestamps never straddle). See the CV table below. |
| Selection | Mean training-CV of the primary metric: **RMSE** (regression), **ROC-AUC** (binary), **balanced accuracy** (multiclass). The test set is never used for selection. A baseline is always a candidate: the training mean, or the class prior (most-frequent class predicted, probabilities = training shares). |
| Tuning | `grid`: small fixed grids (ridge α; logistic C; boosting learning rate × max leaf nodes; forest max_depth × min_samples_leaf) chosen by the same training folds. Tuned CV scores are therefore optimistically biased (stated in the result); the test metrics are the unbiased estimate. |
| Held-out evaluation | Each candidate is fitted on the training split and evaluated once on the test rows. Intervals are seeded percentile bootstraps over test rows (predictions fixed, so they reflect test-sample variability only). The resample count is min(1000, 4×10⁷ / n_test); intervals are omitted if that is below 100. |
| Explainability | Permutation importance on test rows (10 seeded repeats, at most 5 000 seeded test rows), scored with the primary metric. It measures the model's reliance on a feature, not causal effect. Coefficients are reported for linear, ridge and logistic models (per training SD for numeric features). A rank-deficient OLS design reports coefficients as *not identifiable* (predictions remain valid). |

### Cross-validation folds by split strategy

| Split | CV folds |
|---|---|
| random | shuffled KFold |
| stratified | StratifiedKFold |
| group | GroupKFold |
| time | expanding windows over unique-time chunks |

### Models

| Task | Models |
|---|---|
| Regression | `baseline` (mean), `linear` (OLS), `ridge`, `gradient_boosting` (histogram gradient boosting: 200 iterations, seeded, no early stopping; **default tree model**), `random_forest` (100 trees, ≥ 5 rows per leaf, seeded) |
| Classification | `baseline` (prior), `logistic` (L2, C = 1; multinomial for > 2 classes), `gradient_boosting` (default tree model), `random_forest` |

Defaults: baseline + linear/logistic + gradient boosting. Gradient boosting replaced the random forest as the default tree model after benchmarking: 100k-row forest training took minutes. Forests train in parallel but predict single-threaded. Multi-threaded prediction sums tree outputs in thread-completion order, so its last bits varied between calls.

### Metrics

| Metric | Definition | Undefined when |
|---|---|---|
| MAE, RMSE | mean \|e\|, √mean e² on held-out rows | — |
| R² | 1 − SSE/SST of the evaluated rows | target constant in the evaluated rows |
| Accuracy, balanced accuracy | scikit-learn | — |
| Precision / recall / F1 | binary: the positive class under the decision rule P(positive) ≥ threshold; multiclass: macro average | nothing predicted positive / no positive rows |
| ROC-AUC | binary: positive-class probability; multiclass: one-vs-rest macro | a single class in the evaluated rows |
| Log loss | scikit-learn, all classes | no probabilities |

For binary tasks the positive class must be declared, unless the labels are 0/1, false/true or no/yes. Axiom does not guess it.

The threshold table (precision and recall at thresholds 0.1–0.9 on test rows) is descriptive. Choosing a threshold from it uses the test set; confirm any chosen threshold on new data.

### Refusals (never silently "fixed")

| Code | Cause |
|---|---|
| `invalid_target` | a non-numeric regression target, or a continuous float classification target |
| `insufficient_classes` | fewer than 2 classes |
| `too_many_classes` | more than 50 classes |
| `class_too_small` | a class has fewer than folds + 2 rows |
| `class_missing_in_training` | a class is absent from the training split |
| `positive_class_required` | binary labels are not 0/1, false/true or no/yes, and no positive class was given |
| `too_few_rows` / `too_few_groups` / `too_few_time_points` | not enough data for the split or folds |
| `no_usable_features` | every feature was screened out |
| `too_many_rows` | more than 5 M rows or 50 M cells (no silent sampling) |

## Clustering

k-means (k-means++ initialisation, 10 seeded restarts) runs on standardised, imputed features. k is either fixed or chosen as the highest silhouette over k = 2..k_max. Silhouette is computed on at most 10 000 seeded rows; sampling is reported.

Cluster profiles show raw means of numeric features and the modal level of categorical ones.

Caveats, stated in the result:
- There is no ground truth; silhouette is an internal heuristic.
- k-means assumes roughly spherical, similar-size groups.
- Results depend on feature choice and scaling.

## Forecasting

| Step | Rule |
|---|---|
| Series | Time column: date or timestamp (timezone-aware values on the UTC timeline). Value: numeric. Optional aggregation per period (`sum` or `mean`, which requires an explicit frequency). |
| Frequency | Inferred as the finest of hour, day, week, month, quarter or year whose grid all timestamps sit on, with a median step of one period. Otherwise declare it. Repeated timestamps are refused unless aggregated. |
| Gaps | Refused (`series_gaps`, with the missing periods listed) unless `empty_periods = "zero"` for a **summed** quantity. Filled periods are counted. |
| Models | `naive` and `seasonal_naive` are baselines and always included. `ets`: statsmodels ETSModel (additive error; trend none/additive, optionally damped; seasonality none/additive/multiplicative). `arima`: statsmodels ARIMA with the declared order and seasonal order (each 0–3). Season length defaults to hour 24, day 7, week 52, month 12, quarter 4, year none. |
| Backtest | Rolling origin: `origins` forecast origins spaced `step` periods apart (default 1), the last at n − horizon. At each origin every model is re-fitted on periods strictly before it and forecasts `horizon` periods. MAE and RMSE are pooled over all (origin, step) pairs, with a per-step MAE table. A test proves that changing values after an origin does not change that origin's forecasts. |
| Selection | Lowest backtest MAE. The selected model is refitted on all periods for the future forecast. |
| Intervals | Naive: σ̂√h. Seasonal naive: σ̂√(⌊(h−1)/m⌋+1), where σ̂ is the RMS of one-step (seasonal-)naive residuals and intervals are normal (FPP3 §5.5). ETS: statsmodels analytic intervals; multiplicative seasonality uses 1,000 seeded simulated paths. ARIMA: state-space forecast variance. Empirical backtest coverage is reported, and coverage more than 15 points below nominal (with ≥ 20 values) is flagged. |
| Outputs | Rows labelled `history`, `fitted` (in-sample; not evidence of accuracy), `backtest` (held-out) and `forecast`. |

## Model lifecycle

| Stage | Behaviour |
|---|---|
| Persist | The training job writes: (1) the envelope (metrics, split manifest with row-id digests, checks, model card); (2) the model bundle, signed with HMAC-SHA256 under the workspace key, with the tag stored in metadata; (3) the held-out or forecast predictions as Parquet. |
| Reload | The digest and HMAC are verified **before** unpickling, then the environment (Python, scikit-learn, NumPy, statsmodels) must match exactly. Reloaded models reproduce stored predictions bitwise in the same environment (tested). |
| Score | Missing features are refused. A numeric feature that became non-numeric is refused. Type changes are reported. Missing values are imputed and counted, and unseen categories are counted. Output is a new immutable dataset version (`source_format = predictions`) with optional pass-through columns at their native types. It is profiled like any import. |
| Not provided | Model import/upload, raw model download (`403`), and model sharing between workspaces. Backups do not carry the signing key; see ADR-008. |

## Validation (tests in `tests/ml`, `tests/integration/test_api_models.py`)

- **Metric recomputation:** MAE, RMSE, R², accuracy, precision, recall, F1 and ROC-AUC (Mann–Whitney rank formula) recomputed from the stored predictions, to 1e-12.
- **Fast bootstrap path:** checked against scikit-learn definitions.
- **OLS coefficients:** equal NumPy least squares on the reconstructed training design (1e-9), and recover the generating coefficients.
- **Rank-deficient design:** reported as not identifiable.
- **Reproducibility:** same seed gives the same split and metrics; a different seed gives a different recorded split.
- **Split correctness:**
  - group: no shared groups;
  - time: whole days, with max(train) < min(test);
  - preprocessing statistics equal training-row statistics.
- **Leakage and identifiers:** leakage features are flagged; identifier columns are excluded, and the override works.
- **Forecasting:**
  - naive and seasonal-naive forecasts and intervals match hand formulas (1e-12);
  - backtest MAE and RMSE are recomputed;
  - ETS and ARIMA equal direct statsmodels fits (1e-10);
  - the backtest uses no future data;
  - frequency inference, aggregation, gap, duplicate and too-short refusals behave as documented.
- **Model bundles:** reload reproduces predictions and probabilities bitwise (linear, random forest, logistic, ETS, ARIMA, seasonal naive). Tampered files, another workspace's key and an environment mismatch are all refused.
- **Scoring:** missing features and type changes are refused, unknown categories are counted, and pass-through columns keep their types.
- **API:** train → registry → model card and HTML export → score → new dataset version. Refusals covered: unknown column, invalid task, missing features, model download, tampered tag, and scoring a forecast model. API and CLI results are identical.
- **Process isolation:** forced cancellation of a long grid search registers nothing and cleans staging.
