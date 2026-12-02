# ADR-008: Predictive analytics, model lifecycle and trusted model bundles

- **Status:** accepted (P4)
- **Date:** 2026-12-02

## Context

P4 needs three things (Build.md P4):
- supervised learning, clustering and forecasting;
- held-out evaluation with no leakage;
- persisted models that reload reproducibly.

scikit-learn estimators can only be persisted with pickle, and loading a pickle executes code. AGENTS.md forbids loading untrusted serialized models.

## Decision

1. **Dependency.** scikit-learn 1.9.1 (BSD-3-Clause) goes in a new engine extra `ml`. It pulls in joblib, threadpoolctl and cloudpickle, all BSD-3-Clause. Forecasting uses the existing statsmodels and SciPy dependencies. XGBoost, StatsForecast and MLflow are not adopted (Build.md: "only after baseline").
2. **One entry point.** `axiom_engine.ml.core.run_training(path, schema, config, ctx)`:
   - parses a task-discriminated `TrainingConfig` (regression, classification, clustering or forecast);
   - dispatches to the task trainer;
   - returns a `ModelEnvelope`, the model bundle and the predictions.

   Three callers use it: the runner job `model.train`, the CLI `axiom train`, and tests. API/CLI parity is tested.
3. **Leakage-safe pipelines.** Every candidate model is `Pipeline([ColumnTransformer(imputers, scaler, one-hot), estimator])`.
   - Cross-validation clones and refits the whole pipeline on each training fold.
   - The final model is fitted on the training split only, so preprocessing never sees validation or test rows. A test asserts that imputer and scaler statistics equal training-row statistics.
   - Model selection uses mean training-CV of the primary metric:
     - RMSE for regression;
     - ROC-AUC for binary classification;
     - balanced accuracy for multiclass;
     - backtest MAE for forecasting.
   - The test set is evaluated once and never used for selection.
   - A baseline (training mean, class prior, or naive/seasonal naive) is always evaluated.
4. **Splits.** Four strategies, each verified after construction, with the verification reported as checks:
   - **random**;
   - **stratified**;
   - **group:** no group in both train and test, or across CV folds;
   - **time:** cut on a time boundary so `max(train) < min(test)`, with expanding-window CV folds over unique times.

   The manifest records the seed, row counts, sha256 digests of the train and test row ids, and per-split class counts.
5. **Screening.**
   - **Target-free, all rows:** constant features are excluded. Identifier-like features (≥ 90 % distinct strings, or unique evenly spaced integers) are excluded unless confirmed in `keep_flagged`.
   - **Training rows only:** a feature equal to the target, or one that alone predicts it at ≥ 0.98 (3-fold CV of a depth-4 tree), is flagged as possible leakage. The status becomes `assumption_warning`, and the feature is not silently dropped.
6. **Metrics and uncertainty.** scikit-learn implementations are used, and undefined values are null with a reason (e.g. precision with no predicted positives). Held-out metrics get seeded percentile-bootstrap intervals over test rows, bounded to 4×10⁷ row-resamples. The bootstrap recomputation path is vectorised and tested against scikit-learn.
7. **Explainability.**
   - Permutation importance is computed on held-out rows.
   - Coefficients are reported for linear, ridge and logistic models.
   - OLS uses reference-level (drop-first) encoding. A rank-deficient design reports coefficients as not identifiable; predictions are still valid.
8. **Forecasting.**
   - Requires a regular series: frequency is inferred or declared; gaps are refused unless empty periods of a summed quantity are declared zero.
   - Evaluation is a rolling-origin backtest: each origin refits on strictly earlier data, and a test proves that later values do not change earlier backtest forecasts.
   - Interval methods: naive formulas from FPP3; statsmodels for ETS and ARIMA; seeded simulation for multiplicative ETS. Empirical coverage is reported.
   - Outputs are labelled `history`, `fitted`, `backtest` and `forecast`.
9. **Trusted model bundles.**
   - Each bundle is pickled and authenticated with HMAC-SHA256 under a per-workspace key (`secrets/model_signing_key`, created with `O_EXCL` and owner-only permissions).
   - The tag is stored in `model_versions.model_tag`, not in the file.
   - Loading verifies, in order: the content digest, the HMAC (constant-time) **before** unpickling, the format, and that Python, scikit-learn, NumPy and statsmodels versions match exactly.
   - There is no model import or upload endpoint, and raw model files cannot be downloaded (`403 model_download_disabled`).
   - Backups exclude the key. Restored models keep their metadata, metrics and predictions, but need the original key (copied deliberately) or retraining.
   - This prevents substituted or corrupted files from being loaded. It is not a defence against someone who can already read the workspace secrets.
10. **Inference** validates the feature schema before scoring:
    - missing features are refused, never filled in;
    - a numeric feature that became non-numeric is refused;
    - type changes are reported;
    - missing values are imputed and counted;
    - unseen categories are counted and encoded as infrequent/unseen.

    The output is a new immutable dataset version (`source_format = predictions`). Pass-through columns are joined in DuckDB so they keep their native types.
11. **Determinism.** Same data, configuration, seed and environment give identical results. Forests train in parallel with seeds but **predict single-threaded**: parallel prediction sums tree outputs in thread-completion order, which changed the last bits between calls (found by the reload test). Reload reproduces predictions bitwise in the same environment. Cross-machine bitwise equality is not claimed.
12. **Default tree model.** Histogram gradient boosting (scikit-learn `HistGradientBoosting*`; 200 iterations, seeded, no early stopping) is the default tree-based candidate. The random forest (100 trees, ≥ 5 rows per leaf) remains selectable. Benchmarks drove this: with the original forest defaults (200 fully grown trees), a 100k-row regression took 407 s and 2.6 GB, mostly forest fitting across 6 CV/final fits plus single-threaded importance predictions.
13. **Persistence.**
    - Migration `0007_models` adds `model_versions` (envelope, bundle, tag, predictions artifact, feature schema, metrics summary, environment hash) and `model_predictions`.
    - API endpoints:
      - `GET /ml/model-types`
      - `GET /ml/training-schema`
      - `POST /dataset-versions/{id}/model-trainings`
      - `GET /projects/{id}/models`
      - `GET /models/{id}`
      - `GET /models/{id}/export?format=json|model_card|html`
      - `POST /models/{id}/predictions`
      - `GET /models/{id}/predictions`

## Alternatives considered

- **skops** (safe serialization with a trusted-type list): adds a dependency and requires maintaining a type allowlist for every pipeline component. Both approaches give equivalent protection for locally generated models; HMAC is simpler. Reconsider when model sharing between workspaces is needed (P7/P8).
- **ONNX export:** does not cover all components (e.g. the infrequent-category encoder) and adds a runtime. Deferred.
- **MLflow registry:** a metadata table is enough for local single-user use (Build.md: adapters only if justified).
- **Nested CV for tuning:** too costly by default. Tuned CV scores are labelled optimistically biased, and the test set remains the unbiased estimate.

## Not in P4 (documented, not claimed)

- workflow nodes for training and prediction (P7 compiler integration);
- calibration curves;
- SHAP;
- multi-series forecasting, exogenous regressors and holiday effects;
- portable model export.
