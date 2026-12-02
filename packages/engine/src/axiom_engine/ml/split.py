"""Train/test splitting and training-only cross-validation folds.

* random     – seeded shuffle; CV = shuffled KFold.
* stratified – class proportions preserved (StratifiedShuffleSplit / StratifiedKFold).
* group      – whole groups go to one side (GroupShuffleSplit / GroupKFold); the realised
               test fraction is by rows and is reported (it differs from the requested
               fraction of groups).
* time       – rows ordered by the time column; the test set is the latest rows, cut on a
               time boundary so equal timestamps never straddle train and test
               (max(train) < min(test)); CV = expanding windows over unique-time chunks, each
               validating on strictly later times than it trains on.

Every split is verified after construction and the verification is reported as checks.
"""

from __future__ import annotations

import hashlib
import math
from dataclasses import dataclass
from typing import Any

from axiom_engine.contracts.ml import SplitConfig, SplitManifest
from axiom_engine.contracts.stats import AssumptionCheck
from axiom_engine.errors import EngineError


@dataclass
class Split:
    train: Any  # positions into the (filtered) data arrays
    test: Any
    folds: list[tuple[Any, Any]]  # positions *within train*
    cv_strategy: str
    manifest: SplitManifest
    checks: list[AssumptionCheck]


def _digest(rows: Any) -> str:
    import numpy as np  # noqa: PLC0415

    return hashlib.sha256(np.sort(np.asarray(rows, dtype=np.int64)).tobytes()).hexdigest()


def _time_folds(keys: Any, k: int) -> list[tuple[Any, Any]]:
    """Expanding-window folds on sorted unique times (positions refer to ``keys``)."""
    import numpy as np  # noqa: PLC0415

    uniq = np.unique(keys)
    if len(uniq) < k + 1:
        raise EngineError(
            "too_few_time_points",
            f"Time-ordered cross-validation with {k} folds needs at least {k + 1} distinct "
            f"training times; found {len(uniq)}.",
        )
    chunks = np.array_split(uniq, k + 1)
    folds = []
    for i in range(1, k + 1):
        cut = chunks[i][0]
        end = chunks[i][-1]
        tr = np.nonzero(keys < cut)[0]
        va = np.nonzero((keys >= cut) & (keys <= end))[0]
        folds.append((tr, va))
    return folds


def make_split(
    cfg: SplitConfig,
    task: str,
    row_number: Any,
    y: Any,
    *,
    groups: Any | None = None,
    time_key: Any | None = None,
    time_text: Any | None = None,
) -> Split:
    import numpy as np  # noqa: PLC0415
    from sklearn.model_selection import (  # noqa: PLC0415
        GroupKFold,
        GroupShuffleSplit,
        KFold,
        StratifiedKFold,
        StratifiedShuffleSplit,
    )

    n = len(row_number)
    idx = np.arange(n)
    k = cfg.cv_folds
    checks: list[AssumptionCheck] = []
    extra: dict[str, Any] = {}
    if cfg.strategy == "stratified" and task != "classification":
        raise EngineError("invalid_split", "Stratified splitting needs a classification target.")
    n_test = math.ceil(n * cfg.test_fraction)
    if n - n_test < 2 * k or n_test < 2:
        raise EngineError(
            "too_few_rows",
            f"{n} usable rows are too few for a {cfg.test_fraction:.0%} test set and "
            f"{k}-fold cross-validation.",
        )

    if cfg.strategy == "random":
        rng = np.random.default_rng(cfg.seed)
        perm = rng.permutation(n)
        test, train = np.sort(perm[:n_test]), np.sort(perm[n_test:])
        folds = list(KFold(k, shuffle=True, random_state=cfg.seed).split(train))
        cv = f"KFold(k={k}, shuffled, seed={cfg.seed})"
    elif cfg.strategy == "stratified":
        sss = StratifiedShuffleSplit(1, test_size=n_test, random_state=cfg.seed)
        train, test = next(sss.split(idx, y))
        train, test = np.sort(train), np.sort(test)
        folds = list(StratifiedKFold(k, shuffle=True, random_state=cfg.seed).split(train, y[train]))
        cv = f"StratifiedKFold(k={k}, shuffled, seed={cfg.seed})"
    elif cfg.strategy == "group":
        if groups is None:
            raise EngineError("invalid_split", "A group split needs a group column.")
        n_groups = len(set(groups.tolist()))
        if n_groups < k + 2:
            raise EngineError(
                "too_few_groups",
                f"A group split with {k}-fold CV needs at least {k + 2} groups; found {n_groups}.",
            )
        gss = GroupShuffleSplit(1, test_size=cfg.test_fraction, random_state=cfg.seed)
        train, test = next(gss.split(idx, groups=groups))
        train, test = np.sort(train), np.sort(test)
        folds = list(GroupKFold(k).split(train, groups=groups[train]))
        cv = f"GroupKFold(k={k})"
        g_train, g_test = set(groups[train].tolist()), set(groups[test].tolist())
        overlap = len(g_train & g_test)
        fold_overlap = sum(
            len(set(groups[train][a].tolist()) & set(groups[train][b].tolist())) for a, b in folds
        )
        extra |= {
            "group_column": cfg.group_column,
            "n_groups_train": len(g_train),
            "n_groups_test": len(g_test),
            "group_overlap": overlap,
        }
        checks.append(
            AssumptionCheck(
                assumption_id="group_separation",
                method="set intersection of group keys (train vs test, and within every CV fold)",
                statistic=float(overlap + fold_overlap),
                finding="no_evidence_against" if overlap + fold_overlap == 0 else "violated",
                note=f"{overlap} groups shared by train and test; {fold_overlap} shared inside CV folds.",
            )
        )
    else:  # time
        if time_key is None:
            raise EngineError("invalid_split", "A time split needs a time column.")
        order = np.argsort(time_key, kind="stable")
        sorted_keys = time_key[order]
        cut_value = sorted_keys[n - n_test]
        train = np.sort(np.nonzero(time_key < cut_value)[0])
        test = np.sort(np.nonzero(time_key >= cut_value)[0])
        if len(train) < 2 * k:
            raise EngineError(
                "too_few_rows",
                "Too few rows precede the time cut-off (many rows share the latest times).",
            )
        folds = _time_folds(time_key[train], k)
        cv = f"expanding-window time folds (k={k}, cut on unique times)"
        tmax = float(time_key[train].max())
        tmin = float(time_key[test].min())
        leak = sum(int(time_key[train][va].min() <= time_key[train][tr].max()) for tr, va in folds)
        txt_train = time_text[train][np.argmax(time_key[train])] if time_text is not None else None
        txt_test = time_text[test][np.argmin(time_key[test])] if time_text is not None else None
        extra |= {
            "time_column": cfg.time_column,
            "train_time_max": None if txt_train is None else str(txt_train),
            "test_time_min": None if txt_test is None else str(txt_test),
        }
        ok = tmax < tmin and leak == 0
        checks.append(
            AssumptionCheck(
                assumption_id="temporal_order",
                method="max(train time) < min(test time); every CV fold validates on later times",
                statistic=float(leak + (0 if tmax < tmin else 1)),
                finding="no_evidence_against" if ok else "violated",
                note=f"Training ends {extra['train_time_max']}; testing starts {extra['test_time_min']}.",
            )
        )
    overlap_rows = len(np.intersect1d(train, test))
    checks.append(
        AssumptionCheck(
            assumption_id="holdout_separation",
            method="row-identity intersection of train and test",
            statistic=float(overlap_rows),
            finding="no_evidence_against"
            if overlap_rows == 0 and len(train) + len(test) == n
            else "violated",
            note=f"{len(train):,} training rows and {len(test):,} test rows; no row is in both.",
        )
    )
    class_counts = None
    if task == "classification":

        def counts(pos: Any) -> dict[str, int]:
            vals, cnt = np.unique(y[pos], return_counts=True)
            return {str(v): int(c) for v, c in zip(vals, cnt, strict=True)}

        class_counts = {"train": counts(train), "test": counts(test)}
    manifest = SplitManifest(
        strategy=cfg.strategy,
        seed=cfg.seed,
        test_fraction=cfg.test_fraction,
        n_train=len(train),
        n_test=len(test),
        cv_folds=k,
        cv_strategy=cv,
        cv_fold_sizes=[(len(a), len(b)) for a, b in folds],
        cv_fold_validation_sha256=[_digest(row_number[train][b]) for _, b in folds],
        train_rows_sha256=_digest(row_number[train]),
        test_rows_sha256=_digest(row_number[test]),
        class_counts=class_counts,
        **extra,
    )
    return Split(train, test, folds, cv, manifest, checks)
