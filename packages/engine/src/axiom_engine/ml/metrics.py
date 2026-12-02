"""Evaluation metrics (scikit-learn implementations) with explicit undefined cases.

* Regression: MAE, RMSE, R² (R² undefined when the evaluated target is constant).
* Classification: accuracy, balanced accuracy, precision / recall / F1 (binary: the positive
  class; multiclass: macro average), ROC-AUC (binary: positive-class probability;
  multiclass: one-vs-rest macro; undefined when the evaluated rows contain one class),
  log loss. Precision is undefined (not 0) when nothing is predicted positive.
* Held-out uncertainty: seeded percentile bootstrap over test rows (predictions fixed, so it
  reflects test-sample variability only, not refitting variability).
"""

from __future__ import annotations

import math
from typing import Any

from axiom_engine.contracts.ml import MetricValue

REG_PRIMARY = "rmse"
BOOT_WORK = 40_000_000  # test rows × resamples


def _val(name: str, value: float | None, hib: bool, reason: str | None = None) -> MetricValue:
    if value is not None and not math.isfinite(value):
        value, reason = None, reason or "not finite"
    return MetricValue(
        name=name,
        value=value,
        higher_is_better=hib,
        undefined_reason=None if value is not None else reason,
    )


def regression_values(y: Any, pred: Any) -> dict[str, float | None]:
    import numpy as np  # noqa: PLC0415

    err = pred - y
    out: dict[str, float | None] = {
        "mae": float(np.mean(np.abs(err))),
        "rmse": float(np.sqrt(np.mean(err**2))),
    }
    ss_tot = float(np.sum((y - y.mean()) ** 2))
    out["r2"] = None if ss_tot == 0 else 1.0 - float(np.sum(err**2)) / ss_tot
    return out


REG_HIB = {"mae": False, "rmse": False, "r2": True}
REG_REASON = {"r2": "the evaluated target is constant (zero variance)"}
CLF_HIB = {
    "accuracy": True,
    "balanced_accuracy": True,
    "precision": True,
    "recall": True,
    "f1": True,
    "roc_auc": True,
    "log_loss": False,
}


def classification_values(
    y: Any, pred: Any, proba: Any | None, classes: list[str], positive: str | None
) -> tuple[dict[str, float | None], dict[str, str]]:
    import numpy as np  # noqa: PLC0415
    from sklearn import metrics as skm  # noqa: PLC0415

    reasons: dict[str, str] = {}
    out: dict[str, float | None] = {
        "accuracy": float(skm.accuracy_score(y, pred)),
        "balanced_accuracy": float(skm.balanced_accuracy_score(y, pred)),
    }
    binary = len(classes) == 2
    if binary and positive is not None:
        tp = int(np.sum((pred == positive) & (y == positive)))
        pp = int(np.sum(pred == positive))
        ap = int(np.sum(y == positive))
        out["precision"] = tp / pp if pp else None
        out["recall"] = tp / ap if ap else None
        if pp == 0:
            reasons["precision"] = "no rows were predicted positive"
        if ap == 0:
            reasons["recall"] = "no positive rows among the evaluated rows"
        p, r = out["precision"], out["recall"]
        out["f1"] = (2 * p * r / (p + r)) if p is not None and r is not None and p + r > 0 else None
        if out["f1"] is None:
            reasons["f1"] = "precision or recall is undefined or both are 0"
    else:
        out["precision"] = float(
            skm.precision_score(y, pred, average="macro", labels=classes, zero_division=np.nan)
        )
        out["recall"] = float(
            skm.recall_score(y, pred, average="macro", labels=classes, zero_division=np.nan)
        )
        out["f1"] = float(
            skm.f1_score(y, pred, average="macro", labels=classes, zero_division=np.nan)
        )
        for m in ("precision", "recall", "f1"):
            v = out[m]
            if v is None or not math.isfinite(v):
                out[m] = None
                reasons[m] = "undefined for at least one class (no predicted or no actual rows)"
    present = len(set(np.asarray(y).tolist()))
    if proba is None:
        out["roc_auc"] = out["log_loss"] = None
        reasons["roc_auc"] = reasons["log_loss"] = "the model gives no probabilities"
    elif present < 2:
        out["roc_auc"] = None
        reasons["roc_auc"] = "the evaluated rows contain a single class"
        out["log_loss"] = float(skm.log_loss(y, proba, labels=classes))
    else:
        if binary:
            pos_idx = classes.index(positive) if positive in classes else 1
            out["roc_auc"] = float(skm.roc_auc_score(y == classes[pos_idx], proba[:, pos_idx]))
        elif present == len(classes):
            out["roc_auc"] = float(
                skm.roc_auc_score(y, proba, multi_class="ovr", average="macro", labels=classes)
            )
        else:
            out["roc_auc"] = None
            reasons["roc_auc"] = (
                "not every class occurs in the evaluated rows (one-vs-rest AUC undefined)"
            )
        out["log_loss"] = float(skm.log_loss(y, proba, labels=classes))
    return out, reasons


def metric_list(
    values: dict[str, float | None], hib: dict[str, bool], reasons: dict[str, str]
) -> list[MetricValue]:
    return [_val(k, values.get(k), hib[k], reasons.get(k)) for k in hib]


def cv_summary(
    fold_values: list[dict[str, float | None]], hib: dict[str, bool]
) -> list[MetricValue]:
    import numpy as np  # noqa: PLC0415

    out = []
    for k, h in hib.items():
        vals = [v[k] for v in fold_values if v.get(k) is not None]
        if len(vals) < len(fold_values):
            out.append(
                MetricValue(
                    name=k,
                    value=None,
                    higher_is_better=h,
                    undefined_reason=f"undefined in {len(fold_values) - len(vals)} of {len(fold_values)} folds",
                )
            )
            continue
        arr = np.asarray(vals, dtype=float)
        out.append(
            MetricValue(
                name=k,
                value=float(arr.mean()),
                sd=float(arr.std(ddof=1)) if len(arr) > 1 else None,
                higher_is_better=h,
            )
        )
    return out


def bootstrap_ci(
    metrics: list[MetricValue],
    compute: Any,  # Callable[[ndarray positions], dict[str, float|None]]
    n: int,
    *,
    seed: int,
    names: tuple[str, ...],
    level: float = 0.95,
) -> int:
    """Attach percentile bootstrap intervals in place; returns the resample count used."""
    import numpy as np  # noqa: PLC0415

    b = int(min(1000, BOOT_WORK // max(n, 1)))
    if b < 100:  # too large to resample within the work bound; intervals stay absent
        return 0
    rng = np.random.default_rng(seed)
    draws: dict[str, list[float]] = {k: [] for k in names}
    for _ in range(b):
        pos = rng.integers(0, n, n)
        vals = compute(pos)
        for k in names:
            v = vals.get(k)
            if v is not None and math.isfinite(v):
                draws[k].append(v)
    lo, hi = (1 - level) / 2 * 100, (1 + level) / 2 * 100
    for m in metrics:
        d = draws.get(m.name)
        if m.value is None or not d or len(d) < 0.9 * b:
            continue
        m.ci_low, m.ci_high = (float(x) for x in np.percentile(d, [lo, hi]))
        m.ci_level = level
        m.ci_method = f"percentile bootstrap over test rows ({b} resamples, seed {seed})"
    return b


def fast_classification(
    y: Any, pred: Any, proba: Any | None, classes: list[str], positive: str | None
) -> Any:
    """Vectorised re-computation of accuracy, balanced accuracy, precision/recall/F1 and
    binary ROC-AUC (rank formula) for bootstrap resamples. Matches the scikit-learn
    definitions used for the point estimates (tested)."""
    import numpy as np  # noqa: PLC0415
    from scipy.stats import rankdata  # noqa: PLC0415

    lookup = {c: i for i, c in enumerate(classes)}
    yc = np.fromiter((lookup[str(v)] for v in y), dtype=np.int64, count=len(y))
    pc = np.fromiter((lookup[str(v)] for v in pred), dtype=np.int64, count=len(pred))
    k = len(classes)
    pi = classes.index(positive) if positive is not None else None
    score = proba[:, pi] if proba is not None and pi is not None else None

    def compute(pos: Any) -> dict[str, float | None]:
        yy, pp = yc[pos], pc[pos]
        cm = np.bincount(yy * k + pp, minlength=k * k).reshape(k, k)
        support = cm.sum(axis=1)
        predicted = cm.sum(axis=0)
        diag = np.diag(cm).astype(float)
        out: dict[str, float | None] = {
            "accuracy": float(diag.sum() / len(pos)),
            "balanced_accuracy": float(np.mean(diag[support > 0] / support[support > 0])),
        }
        if pi is not None:
            prec = diag[pi] / predicted[pi] if predicted[pi] else None
            rec = diag[pi] / support[pi] if support[pi] else None
        else:
            prec = float(np.mean(diag / predicted)) if np.all(predicted) else None
            rec = float(np.mean(diag / support)) if np.all(support) else None
        out["precision"], out["recall"] = prec, rec
        if pi is not None:
            out["f1"] = 2 * prec * rec / (prec + rec) if prec and rec else None
        elif np.all(predicted) and np.all(support):
            p_c, r_c = diag / predicted, diag / support
            with np.errstate(invalid="ignore", divide="ignore"):
                f = np.where(p_c + r_c > 0, 2 * p_c * r_c / (p_c + r_c), 0.0)
            out["f1"] = float(np.mean(f))
        else:
            out["f1"] = None
        if score is not None:
            is_pos = yy == pi
            n1 = int(is_pos.sum())
            n0 = len(pos) - n1
            if n1 and n0:
                r = rankdata(score[pos])
                out["roc_auc"] = float((r[is_pos].sum() - n1 * (n1 + 1) / 2) / (n1 * n0))
            else:
                out["roc_auc"] = None
        return out

    return compute
