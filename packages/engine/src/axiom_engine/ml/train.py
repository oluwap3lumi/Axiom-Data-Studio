"""Supervised (regression / classification) and clustering training.

Sequence (supervised): resolve + load features → exclude rows without a target (counted) →
target-free feature screening → split (verified) → target-leakage screening on *training
rows only* → for each candidate: optional grid tuning and K-fold CV on training rows (the
pipeline, including preprocessing, is re-fitted per fold) → fit on the training split →
evaluate once on the held-out test rows → select by CV (never by test) → explain the
selected model on test rows → model card.
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from typing import Any

from axiom_engine.contracts.envelope import Notice
from axiom_engine.contracts.ml import (
    CandidateResult,
    ClusteringConfig,
    FeatureSpec,
    LeakageFlag,
    MetricValue,
    ModelCard,
    ModelResult,
    SupervisedConfig,
)
from axiom_engine.contracts.schema import DatasetSchema
from axiom_engine.contracts.stats import AssumptionCheck, Exclusion, ResultTable, SampleAccounting
from axiom_engine.errors import EngineError
from axiom_engine.execution.context import ExecutionContext
from axiom_engine.ml import metrics as mt
from axiom_engine.ml.data import load_model_data, resolve_features, screen_features
from axiom_engine.ml.models import (
    ModelSpec,
    build_pipeline,
    get_spec,
    preprocessing_description,
    preprocessor,
    resolve_models,
)
from axiom_engine.ml.split import make_split
from axiom_engine.stats.core import as_json_scalar

MAX_CLASSES = 50
SILHOUETTE_SAMPLE = 5_000  # O(sample²) distances; bounded memory
SCORER_LABEL = {
    "neg_root_mean_squared_error": "RMSE (as −RMSE; larger drop = more reliance)",
    "roc_auc": "ROC-AUC",
    "balanced_accuracy": "balanced accuracy",
}
LEAK_THRESHOLD = 0.98
LEAK_SAMPLE = 50_000
IMPORTANCE_SAMPLE = 5_000  # seeded test rows; 10 repeats × features single-threaded predictions
CHART_POINTS = 2_000
COMMON_LIMITS = [
    "Held-out metrics estimate performance on data like the test rows (same population, "
    "period and collection process); they are not guarantees under drift or shifted data.",
    "Predictive associations are not causal effects; changing a feature need not change the outcome.",
]


@dataclass
class TrainOutput:
    result: ModelResult
    bundle: dict[str, Any]
    predictions: Any  # pandas.DataFrame
    warnings: list[Notice] = field(default_factory=list)
    n_rows: int = 0
    n_used: int = 0
    seed: int | None = None


def _np() -> Any:
    import numpy as np  # noqa: PLC0415

    return np


def _binary_positive(classes: list[str], requested: str | None) -> str | None:
    if len(classes) != 2:
        if requested is not None:
            raise EngineError(
                "invalid_config", "positive_class applies only to binary classification."
            )
        return None
    if requested is not None:
        if requested not in classes:
            raise EngineError(
                "invalid_config",
                f"positive_class '{requested[:60]}' is not one of the classes {classes}.",
            )
        return requested
    lowered = {c.lower(): c for c in classes}
    for a, b in (("0", "1"), ("false", "true"), ("no", "yes")):
        if set(lowered) == {a, b}:
            return lowered[b]
    raise EngineError(
        "positive_class_required",
        f"Choose which class is the event (positive_class): {classes}. Axiom does not guess it.",
    )


def _scorer(task: str, n_classes: int) -> tuple[str, str]:
    """(metric name in our tables, scikit-learn scorer string)."""
    if task == "regression":
        return "rmse", "neg_root_mean_squared_error"
    if n_classes == 2:
        return "roc_auc", "roc_auc"
    return "balanced_accuracy", "balanced_accuracy"


def single_thread_predict(pipe: Any) -> None:
    """Predict with one thread: parallel forests sum tree outputs in thread-completion order,
    so multi-threaded predictions differ in the last bits between calls. Training stays
    parallel (and seeded, hence deterministic)."""
    model = pipe["model"]
    if "n_jobs" in model.get_params():
        model.set_params(n_jobs=1)


class _Predictor:
    """Applies the decision rule consistently (binary threshold on the positive class)."""

    def __init__(self, task: str, classes: list[str], positive: str | None, threshold: float):
        self.task, self.classes, self.positive, self.threshold = task, classes, positive, threshold

    def __call__(self, pipe: Any, X: Any) -> tuple[Any, Any | None]:
        np = _np()
        single_thread_predict(pipe)
        if self.task == "regression":
            return np.asarray(pipe.predict(X), dtype=float), None
        model_classes = [str(c) for c in pipe.classes_]
        proba = None
        if hasattr(pipe, "predict_proba"):
            raw = pipe.predict_proba(X)
            proba = np.zeros((len(X), len(self.classes)))
            for j, c in enumerate(model_classes):
                proba[:, self.classes.index(c)] = raw[:, j]
        if proba is None:
            return np.asarray(pipe.predict(X), dtype=object), None
        if self.positive is not None:
            pi = self.classes.index(self.positive)
            other = self.classes[1 - pi]
            pred = np.where(proba[:, pi] >= self.threshold, self.positive, other).astype(object)
        else:
            pred = np.asarray(self.classes, dtype=object)[np.argmax(proba, axis=1)]
        return pred, proba


def _values(  # noqa: PLR0917 - mirrors the metric functions' argument order
    task: str, y: Any, pred: Any, proba: Any, classes: list[str], positive: str | None
) -> tuple[dict[str, float | None], dict[str, str]]:
    if task == "regression":
        return mt.regression_values(y, pred), dict(mt.REG_REASON)
    return mt.classification_values(y, pred, proba, classes, positive)


def _leakage(
    X: Any, y: Any, features: list[FeatureSpec], task: str, *, seed: int, groups: Any | None
) -> tuple[list[LeakageFlag], bool]:
    """Training-rows-only screening: a feature equal to the target, or one that alone predicts
    it almost perfectly (3-fold CV of a depth-4 tree). Flags are warnings for review."""
    np = _np()
    from sklearn.model_selection import GroupKFold, KFold, cross_val_score  # noqa: PLC0415
    from sklearn.pipeline import Pipeline  # noqa: PLC0415
    from sklearn.tree import DecisionTreeClassifier, DecisionTreeRegressor  # noqa: PLC0415

    sampled = len(X) > LEAK_SAMPLE
    if sampled:
        pos = np.sort(np.random.default_rng(seed).choice(len(X), LEAK_SAMPLE, replace=False))
        X, y = X.iloc[pos], y[pos]
        groups = groups[pos] if groups is not None else None
    flags: list[LeakageFlag] = []
    yt = np.asarray([str(v) for v in y], dtype=object) if task == "classification" else y
    for f in features:
        col = X[f.column]
        valid = col.notna().to_numpy()
        if valid.sum() >= 10:
            if task == "classification":
                same = float(
                    np.mean(np.asarray([str(v) for v in col[valid]], dtype=object) == yt[valid])
                )
            elif f.kind == "numeric":
                same = float(np.mean(np.isclose(col.to_numpy()[valid], y[valid])))
            else:
                same = 0.0
            if same >= 0.99:
                flags.append(
                    LeakageFlag(
                        column=f.column,
                        check="equals_target",
                        value=float(same),
                        note=f"Equal to the target in {same:.1%} of training rows.",
                    )
                )
                continue
        est = (
            DecisionTreeRegressor(max_depth=4, random_state=seed)
            if task == "regression"
            else DecisionTreeClassifier(max_depth=4, random_state=seed)
        )
        pipe = Pipeline([("prep", preprocessor([f], scale=False)), ("model", est)])
        cv = (
            GroupKFold(3)
            if groups is not None and len(set(groups.tolist())) >= 3
            else KFold(3, shuffle=True, random_state=seed)
        )
        scoring = "r2" if task == "regression" else "balanced_accuracy"
        try:
            scores = cross_val_score(
                pipe,
                X[[f.column]],
                y,
                cv=cv,
                scoring=scoring,
                groups=groups if isinstance(cv, GroupKFold) else None,
            )
        except ValueError:
            continue
        score = float(np.mean(scores))
        if score >= LEAK_THRESHOLD:
            flags.append(
                LeakageFlag(
                    column=f.column,
                    check="single_feature_predictive",
                    value=score,
                    note=f"On its own this feature predicts the target almost perfectly ({scoring} {score:.3f}, 3-fold CV of a depth-4 tree on training rows). Confirm it is known before the outcome and is not derived from it.",
                )
            )
    return flags, sampled


def _coefficients(
    pipe: Any, spec: ModelSpec, classes: list[str], positive: str | None, X_train: Any
) -> ResultTable | None:
    np = _np()
    if spec.id not in {"linear", "ridge", "logistic"}:
        return None
    names = [str(n) for n in pipe["prep"].get_feature_names_out()]
    model = pipe["model"]
    coef = np.asarray(model.coef_, dtype=float)
    intercept = np.atleast_1d(np.asarray(model.intercept_, dtype=float))
    note = "Coefficients are per one training standard deviation of numeric features (standardised); one-hot columns are relative to "
    note += (
        "the omitted reference level."
        if spec.drop_first
        else "the other levels, with an L2 penalty (shrunk; not unbiased estimates)."
    )
    if spec.id == "linear":
        design = pipe["prep"].transform(X_train)
        full = np.column_stack([np.ones(len(design)), design])
        if np.linalg.matrix_rank(full) < full.shape[1]:
            return ResultTable(
                name="coefficients",
                columns=["term", "coefficient"],
                rows=[[n, None] for n in ["(intercept)", *names]],
                note="Not identifiable: the transformed training design is rank-deficient (collinear features). Predictions remain valid; coefficients are not reported.",
            )
    if coef.ndim == 2 and coef.shape[0] == 1:
        coef, sign_note = coef[0], ""
        if positive is not None and str(model.classes_[1]) != positive:
            coef, intercept = -coef, -intercept
        if positive is not None:
            sign_note = f" Log-odds of '{positive}'."
        return ResultTable(
            name="coefficients",
            columns=["term", "coefficient"],
            rows=[
                ["(intercept)", float(intercept[0])],
                *([n, float(c)] for n, c in zip(names, coef, strict=True)),
            ],
            note=note + sign_note,
        )
    if coef.ndim == 2:  # multinomial: one column per class
        mcls = [str(c) for c in model.classes_]
        rows = [["(intercept)", *(float(v) for v in intercept)]]
        rows += [[n, *(float(v) for v in coef[:, j])] for j, n in enumerate(names)]
        return ResultTable(
            name="coefficients",
            columns=["term", *mcls],
            rows=rows,
            note=note
            + " Multinomial: one log-odds column per class (identified only up to a constant across classes).",
        )
    return ResultTable(
        name="coefficients",
        columns=["term", "coefficient"],
        rows=[
            ["(intercept)", float(intercept[0])],
            *([n, float(c)] for n, c in zip(names, coef, strict=True)),
        ],
        note=note,
    )


def _importance(pipe: Any, X: Any, y: Any, scorer: str, *, seed: int) -> ResultTable:
    np = _np()
    from sklearn.inspection import permutation_importance  # noqa: PLC0415

    sampled = len(X) > IMPORTANCE_SAMPLE
    if sampled:
        pos = np.sort(np.random.default_rng(seed).choice(len(X), IMPORTANCE_SAMPLE, replace=False))
        X, y = X.iloc[pos], y[pos]
    r = permutation_importance(
        pipe, X, y, scoring=scorer, n_repeats=10, random_state=seed, n_jobs=1
    )
    order = np.argsort(-r.importances_mean)
    rows = [
        [str(X.columns[i]), float(r.importances_mean[i]), float(r.importances_std[i])]
        for i in order
    ]
    return ResultTable(
        name="permutation_importance",
        columns=["feature", "mean_score_drop", "sd"],
        rows=rows,
        note=(
            f"Drop in held-out {SCORER_LABEL.get(scorer, scorer)} when one feature's test values are shuffled (10 seeded repeats"
            + (f", {IMPORTANCE_SAMPLE:,} sampled test rows" if sampled else "")
            + "). Measures the model's reliance, not causal influence; correlated features share or mask importance."
        ),
    )


def _metric(ms: list[MetricValue], name: str) -> MetricValue | None:
    return next((m for m in ms if m.name == name), None)


def train_supervised(
    path: Any, schema: DatasetSchema, cfg: SupervisedConfig, ctx: ExecutionContext
) -> TrainOutput:
    np = _np()
    import pandas as pd  # noqa: PLC0415
    from sklearn.base import clone  # noqa: PLC0415
    from sklearn.model_selection import GridSearchCV  # noqa: PLC0415

    task = cfg.task
    features = resolve_features(schema, cfg.features)
    names = {f.column for f in features}
    for special, label in (
        (cfg.target, "target"),
        (cfg.split.group_column, "group column"),
        (cfg.split.time_column, "time column"),
    ):
        if special and special in names:
            raise EngineError(
                "invalid_config",
                f"The {label} '{special}' cannot also be a feature.",
                {"column": special},
            )
    specs = resolve_models(task, cfg.models)
    data = load_model_data(
        path,
        schema,
        features,
        ctx,
        target=cfg.target,
        target_kind=task,
        group_column=cfg.split.group_column if cfg.split.strategy == "group" else None,
        time_column=cfg.split.time_column if cfg.split.strategy == "time" else None,
    )
    if data.target is None or data.target_null is None:  # pragma: no cover - loaded above
        raise EngineError("invalid_target", "The target could not be loaded.")
    keep = ~data.target_null
    exclusions = [
        Exclusion(reason=f"missing target '{cfg.target}'", count=int(data.target_null.sum()))
    ]
    if data.group is not None:
        gnull = np.fromiter(
            (not isinstance(v, str) for v in data.group), dtype=bool, count=data.n_rows
        )
        exclusions.append(Exclusion(reason="missing group key", count=int((gnull & keep).sum())))
        keep &= ~gnull
    if data.time_key is not None:
        tnull = np.isnan(data.time_key)
        exclusions.append(Exclusion(reason="missing time value", count=int((tnull & keep).sum())))
        keep &= ~tnull
    exclusions = [e for e in exclusions if e.count]
    pos_keep = np.nonzero(keep)[0]
    X = data.frame.iloc[pos_keep].reset_index(drop=True)
    y = data.target[pos_keep]
    rown = data.row_number[pos_keep]
    groups = data.group[pos_keep] if data.group is not None else None
    tkey = data.time_key[pos_keep] if data.time_key is not None else None
    ttext = data.time_text[pos_keep] if data.time_text is not None else None
    data.frame = X
    kept, excluded = screen_features(data, cfg.keep_flagged)
    X = X[[f.column for f in kept]]

    classes: list[str] = []
    positive = None
    if task == "classification":
        vals, counts = np.unique(y.astype(str), return_counts=True)
        classes = [str(v) for v in vals]
        y = y.astype(object)
        if len(classes) < 2:
            raise EngineError(
                "insufficient_classes",
                f"The target has {len(classes)} class among usable rows; classification needs at least two.",
            )
        if len(classes) > MAX_CLASSES:
            raise EngineError(
                "too_many_classes",
                f"The target has {len(classes)} distinct values; classification supports at most {MAX_CLASSES}. Is it continuous or an identifier?",
            )
        small = {
            c: int(n) for c, n in zip(classes, counts, strict=True) if n < cfg.split.cv_folds + 2
        }
        if small:
            raise EngineError(
                "class_too_small",
                f"Classes with too few rows for a test set and {cfg.split.cv_folds}-fold CV: {small}. Merge rare classes explicitly or collect more data.",
            )
        positive = _binary_positive(classes, cfg.positive_class)
    split = make_split(cfg.split, task, rown, y, groups=groups, time_key=tkey, time_text=ttext)
    if task == "classification":
        missing_train = [
            c for c in classes if c not in (split.manifest.class_counts or {}).get("train", {})
        ]
        if missing_train:
            raise EngineError(
                "class_missing_in_training",
                f"Classes absent from the training split: {missing_train}. Use a stratified split or merge rare classes.",
            )
    Xtr, Xte = X.iloc[split.train], X.iloc[split.test]
    ytr, yte = y[split.train], y[split.test]
    ctx.check_cancelled()
    flags, leak_sampled = _leakage(
        Xtr,
        ytr,
        kept,
        task,
        seed=cfg.split.seed,
        groups=groups[split.train]
        if groups is not None and cfg.split.strategy == "group"
        else None,
    )
    primary, scorer = _scorer(task, len(classes))
    hib = mt.REG_HIB if task == "regression" else mt.CLF_HIB
    predictor = _Predictor(task, classes, positive, cfg.threshold)
    n_jobs = max(1, ctx.limits.threads)

    candidates: list[CandidateResult] = []
    fitted: dict[str, Any] = {}
    test_out: dict[str, tuple[Any, Any]] = {}
    for spec in specs:
        ctx.check_cancelled()
        started = time.perf_counter()
        pipe = build_pipeline(spec, kept, cfg.split.seed, n_jobs)
        tuned = None
        try:
            if cfg.tuning == "grid" and spec.grid:
                grid = {f"model__{k}": v for k, v in spec.grid.items()}
                gs = GridSearchCV(
                    pipe,
                    grid,
                    cv=split.folds,
                    scoring=scorer,
                    refit=False,
                    n_jobs=1,
                    error_score="raise",
                )
                gs.fit(Xtr, ytr)
                tuned = {
                    k.removeprefix("model__"): as_json_scalar(v) for k, v in gs.best_params_.items()
                }
                pipe.set_params(**gs.best_params_)
            fold_vals = []
            for tr, va in split.folds:
                ctx.check_cancelled()
                p = clone(pipe).fit(Xtr.iloc[tr], ytr[tr])
                pred, proba = predictor(p, Xtr.iloc[va])
                fold_vals.append(_values(task, ytr[va], pred, proba, classes, positive)[0])
            final = clone(pipe).fit(Xtr, ytr)
            pred, proba = predictor(final, Xte)
        except (ValueError, np.linalg.LinAlgError) as exc:
            candidates.append(
                CandidateResult(
                    model_id=spec.id,
                    title=spec.title,
                    library="scikit-learn",
                    params={},
                    is_baseline=spec.baseline,
                    failed_reason=str(exc)[:300],
                )
            )
            continue
        vals, reasons = _values(task, yte, pred, proba, classes, positive)
        test_metrics = mt.metric_list(vals, hib, reasons)
        n_test = len(yte)

        if task == "regression":

            def boot(pos: Any, pred: Any = pred) -> dict[str, float | None]:
                return mt.regression_values(yte[pos], pred[pos])

        else:
            boot = mt.fast_classification(yte, pred, proba, classes, positive)

        mt.bootstrap_ci(
            test_metrics,
            boot,
            n_test,
            seed=cfg.split.seed,
            names=(primary, "mae", "r2") if task == "regression" else (primary, "accuracy", "f1"),
        )
        params = {
            k: as_json_scalar(v)
            for k, v in pipe["model"].get_params().items()
            if isinstance(v, int | float | str | bool | type(None))
        }
        candidates.append(
            CandidateResult(
                model_id=spec.id,
                title=spec.title,
                library="scikit-learn",
                params=params,
                tuned_params=tuned,
                cv=mt.cv_summary(fold_vals, hib),
                test=test_metrics,
                is_baseline=spec.baseline,
                fit_seconds=round(time.perf_counter() - started, 3),
            )
        )
        fitted[spec.id] = final
        test_out[spec.id] = (pred, proba)

    def cv_primary(c: CandidateResult) -> float | None:
        m = _metric(c.cv, primary)
        return None if c.failed_reason is not None or m is None else m.value

    usable = [c for c in candidates if cv_primary(c) is not None]
    if not usable:
        raise EngineError(
            "training_failed",
            "No candidate model could be evaluated: "
            + "; ".join(
                f"{c.model_id}: {c.failed_reason or 'CV metric undefined'}" for c in candidates
            ),
        )
    higher = hib[primary]
    best = max(usable, key=lambda c: (cv_primary(c) or 0.0) * (1 if higher else -1))
    best.selected = True
    spec = get_spec(task, best.model_id)
    pipe = fitted[best.model_id]
    pred, proba = test_out[best.model_id]
    base = next((c for c in candidates if c.is_baseline and c.failed_reason is None), None)

    checks = list(split.checks)
    checks.append(
        AssumptionCheck(
            assumption_id="target_leakage_screen",
            method=f"feature = target; single-feature depth-4 tree, 3-fold CV on training rows ≥ {LEAK_THRESHOLD}"
            + (f" ({LEAK_SAMPLE:,} sampled rows)" if leak_sampled else ""),
            statistic=float(len(flags)),
            finding="evidence_against" if flags else "no_evidence_against",
            note=("Possible leakage: " + ", ".join(f.column for f in flags))
            if flags
            else "No feature alone predicts the target almost perfectly. Screening cannot detect every form of leakage.",
        )
    )
    tables: list[ResultTable] = []
    charts: dict[str, Any] = {}
    interp: list[str] = []
    sel_test = _metric(best.test, primary)
    base_test = _metric(base.test, primary) if base else None
    beat = None
    if (
        sel_test
        and base_test
        and sel_test.value is not None
        and base_test.value is not None
        and not best.is_baseline
    ):
        beat = sel_test.value > base_test.value if higher else sel_test.value < base_test.value
    interp.append(
        f"Selected '{best.title}' by mean {cfg.split.cv_folds}-fold training cross-validation {primary} "
        f"({split.cv_strategy}); the test rows played no part in selection."
    )
    if sel_test and sel_test.value is not None:
        ci = (
            f" (95% CI {sel_test.ci_low:.4g} to {sel_test.ci_high:.4g})"
            if sel_test.ci_low is not None
            else ""
        )
        btxt = (
            f"; baseline {base_test.value:.4g}" if base_test and base_test.value is not None else ""
        )
        interp.append(
            f"Held-out test {primary} on {len(yte):,} rows: {sel_test.value:.4g}{ci}{btxt}."
        )
    if best.is_baseline:
        interp.append(
            "No candidate beat the baseline in cross-validation; the features as given do not show useful predictive signal for this target."
        )
    elif beat is False:
        interp.append(
            "The selected model did not outperform the baseline on held-out rows; treat its predictions as no better than the baseline."
        )
    if cfg.tuning == "grid":
        interp.append(
            "Cross-validation scores of tuned models are optimistically biased (the same folds chose the hyper-parameters); the test metrics are the unbiased estimate."
        )
    if flags:
        interp.append(
            "Possible target leakage flagged for: "
            + ", ".join(f.column for f in flags)
            + ". Review these features before trusting the metrics."
        )

    # Diagnostics on the held-out rows for the selected model.
    rng = np.random.default_rng(cfg.split.seed)
    pts = np.sort(rng.choice(len(yte), min(len(yte), CHART_POINTS), replace=False))
    if task == "regression":
        resid = yte - pred
        charts["actual_vs_predicted"] = {
            "actual": [float(v) for v in yte[pts]],
            "predicted": [float(v) for v in pred[pts]],
            "sampled": bool(len(yte) > CHART_POINTS),
        }
        hist, edges = np.histogram(resid, bins=30)
        charts["residual_histogram"] = {"counts": hist.tolist(), "edges": [float(e) for e in edges]}
        tables.append(
            ResultTable(
                name="residual_summary",
                columns=["statistic", "value"],
                rows=[
                    ["mean", float(resid.mean())],
                    ["sd", float(resid.std(ddof=1))],
                    ["min", float(resid.min())],
                    ["max", float(resid.max())],
                ],
                note="Test-set residuals (actual − predicted) of the selected model.",
            )
        )
    else:
        from sklearn.metrics import confusion_matrix, roc_curve  # noqa: PLC0415

        cm = confusion_matrix(yte.astype(str), pred.astype(str), labels=classes)
        tables.append(
            ResultTable(
                name="confusion_matrix",
                columns=["actual \\ predicted", *classes],
                rows=[[c, *(int(v) for v in cm[i])] for i, c in enumerate(classes)],
                note=f"Held-out test rows; decision rule: {'P(' + positive + ') ≥ ' + str(cfg.threshold) if positive else 'most probable class'}.",
            )
        )
        cc = split.manifest.class_counts or {}
        tables.append(
            ResultTable(
                name="class_balance",
                columns=["class", "train", "test", "train_share"],
                rows=[
                    [
                        c,
                        cc.get("train", {}).get(c, 0),
                        cc.get("test", {}).get(c, 0),
                        cc.get("train", {}).get(c, 0) / max(len(ytr), 1),
                    ]
                    for c in classes
                ],
                note="Class imbalance: accuracy can look high by predicting the majority class; compare balanced accuracy and the baseline.",
            )
        )
        if positive is not None and proba is not None and len(set(yte.tolist())) == 2:
            pi = classes.index(positive)
            fpr, tpr, _ = roc_curve(yte == positive, proba[:, pi])
            grid = np.linspace(0, 1, 101)
            charts["roc_curve"] = {
                "fpr": grid.tolist(),
                "tpr": [float(v) for v in np.interp(grid, fpr, tpr)],
                "positive_class": positive,
            }
            rows = []
            for t in (0.1, 0.2, 0.3, 0.4, 0.5, 0.6, 0.7, 0.8, 0.9):
                pp = proba[:, pi] >= t
                tp = int(np.sum(pp & (yte == positive)))
                prec = tp / int(pp.sum()) if pp.sum() else None
                rec = tp / int(np.sum(yte == positive))
                rows.append([t, prec, rec, int(pp.sum())])
            tables.append(
                ResultTable(
                    name="threshold_table",
                    columns=["threshold", "precision", "recall", "predicted_positive"],
                    rows=rows,
                    note="Descriptive trade-off on test rows. Choosing a threshold from this table uses the test set; confirm any chosen threshold on new data.",
                )
            )
    imp = _importance(pipe, Xte, yte, scorer, seed=cfg.split.seed)
    tables.append(imp)
    coef = _coefficients(pipe, spec, classes, positive, Xtr)
    if coef is not None:
        tables.append(coef)

    out_cols: dict[str, Any] = {
        "row_number": rown[split.test],
        "split": np.full(len(yte), "test", dtype=object),
    }
    if task == "regression":
        out_cols |= {"actual": yte.astype(float), "prediction": pred.astype(float)}
    else:
        out_cols |= {"actual": yte.astype(str), "prediction": pred.astype(str)}
        if proba is not None:
            for j, c in enumerate(classes):
                out_cols[f"p_{c}"[:120]] = proba[:, j]
    predictions = pd.DataFrame(out_cols)

    categories: dict[str, list[str]] = {}
    cat_t = pipe["prep"].named_transformers_.get("cat")
    if cat_t is not None:
        cat_cols = [f.column for f in kept if f.kind == "categorical"]
        for col, cats in zip(cat_cols, cat_t["onehot"].categories_, strict=True):
            categories[col] = [str(c) for c in cats]
    warnings = [Notice(code="possible_leakage", message=f.note, column=f.column) for f in flags]
    warnings += [Notice(code=e.code, message=e.reason, column=e.column) for e in excluded]
    if beat is False or best.is_baseline:
        warnings.append(
            Notice(
                code="no_improvement_over_baseline",
                message="The selected model is not better than the baseline on held-out rows.",
            )
        )
    limitations = list(COMMON_LIMITS)
    if len(yte) < 100:
        limitations.append(
            f"The test set has only {len(yte)} rows; held-out metrics are imprecise (see intervals)."
        )
    if (
        task == "classification"
        and min((split.manifest.class_counts or {}).get("test", {0: 0}).values()) < 10
    ):
        limitations.append(
            "Some classes have fewer than 10 test rows; per-class performance is very uncertain."
        )
    result = ModelResult(
        task=task,
        target=cfg.target,
        features=kept,
        excluded_features=excluded,
        leakage_flags=flags,
        sample=SampleAccounting(
            n_rows=data.n_rows,
            n_used=len(y),
            exclusions=exclusions,
            missing_policy="Rows with a missing target (or group/time key) are excluded; missing feature values are imputed inside the pipeline (fitted on training rows).",
        ),
        split=split.manifest,
        preprocessing=preprocessing_description(kept),
        candidates=candidates,
        selection_rule=f"Highest mean training-CV {primary}"
        if higher
        else f"Lowest mean training-CV {primary}",
        selected_model=best.model_id,
        primary_metric=primary,
        checks=checks,
        tables=tables,
        charts=charts,
        interpretation=interp,
        model_card=ModelCard(
            name=cfg.name or f"{task.title()} of {cfg.target}",
            purpose=cfg.purpose,
            task=task,
            target=cfg.target,
            features=[f.column for f in kept],
            training_data={
                "n_rows": data.n_rows,
                "n_used": len(y),
                "n_train": split.manifest.n_train,
                "n_test": split.manifest.n_test,
                "split": split.manifest.strategy,
                "seed": cfg.split.seed,
            },
            evaluation={
                "primary_metric": primary,
                "test": {m.name: m.value for m in best.test},
                "cv": {m.name: m.value for m in best.cv},
            },
            selected_model=best.title,
            baseline={"model": base.title, "test": {m.name: m.value for m in base.test}}
            if base
            else None,
            limitations=limitations,
            out_of_scope=[
                "Decisions about individuals without human review.",
                "Populations, periods or feature definitions that differ from the training data.",
                "Causal or counterfactual questions.",
            ],
            environment={},
        ),
    )
    bundle = {
        "task": task,
        "model_id": best.model_id,
        "pipeline": pipe,
        "features": [f.model_dump() for f in kept],
        "target": cfg.target,
        "classes": classes,
        "positive_class": positive,
        "threshold": cfg.threshold,
        "categories": categories,
    }
    return TrainOutput(result, bundle, predictions, warnings, data.n_rows, len(y), cfg.split.seed)


def train_clustering(
    path: Any, schema: DatasetSchema, cfg: ClusteringConfig, ctx: ExecutionContext
) -> TrainOutput:
    np = _np()
    import pandas as pd  # noqa: PLC0415
    from sklearn.metrics import silhouette_score  # noqa: PLC0415

    features = resolve_features(schema, cfg.features)
    data = load_model_data(path, schema, features, ctx)
    kept, excluded = screen_features(data, cfg.keep_flagged)
    X = data.frame[[f.column for f in kept]]
    n = len(X)
    ks = [cfg.k] if cfg.k else list(range(2, cfg.k_max + 1))
    if n < 3 * max(ks):
        raise EngineError(
            "too_few_rows",
            f"{n} rows are too few for {max(ks)} clusters (need at least {3 * max(ks)}).",
        )
    spec = get_spec("clustering", "kmeans")
    sample = min(n, SILHOUETTE_SAMPLE)
    candidates: list[CandidateResult] = []
    fits: dict[int, tuple[Any, Any]] = {}
    for k in ks:
        ctx.check_cancelled()
        started = time.perf_counter()
        pipe = build_pipeline(spec, kept, cfg.seed, 1)
        pipe.set_params(model__n_clusters=k)
        labels = pipe.fit_predict(X)
        Z = pipe["prep"].transform(X)
        if len(set(labels.tolist())) < 2:
            sil = None
        else:
            from sklearn import config_context  # noqa: PLC0415

            with config_context(working_memory=128):  # MiB per distance chunk
                sil = float(
                    silhouette_score(
                        Z, labels, sample_size=sample if sample < n else None, random_state=cfg.seed
                    )
                )
        mvals = [
            MetricValue(
                name="silhouette",
                value=sil,
                higher_is_better=True,
                undefined_reason=None if sil is not None else "fewer than two non-empty clusters",
            ),
            MetricValue(
                name="inertia", value=float(pipe["model"].inertia_), higher_is_better=False
            ),
        ]
        candidates.append(
            CandidateResult(
                model_id=f"kmeans_k{k}",
                title=f"k-means (k={k})",
                library="scikit-learn",
                params={"n_clusters": k, "n_init": 10, "random_state": cfg.seed},
                test=mvals,
                fit_seconds=round(time.perf_counter() - started, 3),
            )
        )
        fits[k] = (pipe, labels)
    scored = [(c, k) for c, k in zip(candidates, ks, strict=True) if c.test[0].value is not None]
    if not scored:
        raise EngineError("training_failed", "No clustering produced two or more clusters.")
    best_c, best_k = (
        max(scored, key=lambda t: t[0].test[0].value or float("-inf")) if not cfg.k else scored[0]
    )
    best_c.selected = True
    pipe, labels = fits[best_k]
    sizes = np.bincount(labels, minlength=best_k)
    num = [f.column for f in kept if f.kind == "numeric"]
    cat = [f.column for f in kept if f.kind == "categorical"]
    rows = []
    for c in range(best_k):
        mask = labels == c
        row: list[Any] = [c, int(sizes[c]), float(sizes[c] / n)]
        row += [float(np.nanmean(X[col].to_numpy()[mask])) if mask.any() else None for col in num]
        for col in cat:
            vc = X[col][mask].value_counts()
            row.append(f"{vc.index[0]} ({vc.iloc[0] / mask.sum():.0%})" if len(vc) else None)
        rows.append(row)
    approx = sample < n
    result = ModelResult(
        task="clustering",
        features=kept,
        excluded_features=excluded,
        sample=SampleAccounting(
            n_rows=data.n_rows,
            n_used=n,
            missing_policy="All rows used; missing feature values imputed (median / '(missing)').",
        ),
        preprocessing=preprocessing_description(kept),
        candidates=candidates,
        selection_rule="Fixed k" if cfg.k else f"Highest silhouette over k = 2..{cfg.k_max}",
        selected_model=best_c.model_id,
        primary_metric="silhouette",
        checks=[
            AssumptionCheck(
                assumption_id="silhouette_estimate",
                method="silhouette on standardised features",
                finding="not_assessed",
                note=(
                    f"Silhouette estimated on {sample:,} seeded sampled rows of {n:,}."
                    if approx
                    else "Silhouette computed on all rows."
                ),
            )
        ],
        tables=[
            ResultTable(
                name="cluster_profiles",
                columns=[
                    "cluster",
                    "rows",
                    "share",
                    *(f"mean {c}" for c in num),
                    *(f"mode {c}" for c in cat),
                ],
                rows=rows,
                note="Numeric columns: means of raw (unimputed, unscaled) values; categorical: most common level.",
            )
        ],
        interpretation=[
            f"Selected k = {best_k} (silhouette {best_c.test[0].value:.3f}"
            + ("; fixed by configuration)." if cfg.k else "; highest of the evaluated k)."),
            "Clusters are a partition imposed by k-means (roughly spherical, similar-size groups in standardised feature space); they are not proof of natural types.",
            "Results depend on the chosen features and their scaling; silhouette compares partitions of the same data only.",
        ],
        model_card=ModelCard(
            name=cfg.name or "Clustering",
            purpose=cfg.purpose,
            task="clustering",
            target=None,
            features=[f.column for f in kept],
            training_data={"n_rows": data.n_rows, "n_used": n, "seed": cfg.seed},
            evaluation={
                "silhouette": best_c.test[0].value,
                "inertia": best_c.test[1].value,
                "silhouette_sampled": approx,
            },
            selected_model=best_c.title,
            baseline=None,
            limitations=[
                "Unsupervised: there is no ground truth; the silhouette is an internal heuristic, not accuracy.",
                "k-means is sensitive to outliers, scaling and the chosen k.",
            ],
            out_of_scope=["Labelling individuals with consequential decisions without review."],
            environment={},
        ),
    )
    preds = pd.DataFrame({"row_number": data.row_number, "cluster": labels.astype(np.int64)})
    bundle = {
        "task": "clustering",
        "model_id": best_c.model_id,
        "pipeline": pipe,
        "features": [f.model_dump() for f in kept],
        "target": None,
        "classes": [],
        "positive_class": None,
        "threshold": None,
        "categories": {},
    }
    warnings = [Notice(code=e.code, message=e.reason, column=e.column) for e in excluded]
    return TrainOutput(result, bundle, preds, warnings, data.n_rows, n, cfg.seed)
