"""Supervised learning: reproducible held-out metrics, baselines, split correctness, leakage
safeguards and invalid inputs — checked against independent computations."""

from __future__ import annotations

import datetime as dt
from pathlib import Path

import numpy as np
import pytest
from scipy.stats import rankdata

from axiom_engine.errors import EngineError
from axiom_engine.ml import metrics as mt
from tests.ml.helpers import (
    CAT_EFFECT,
    D,
    F,
    S,
    candidate,
    classification_data,
    metric,
    regression_data,
    selected,
    table,
    train,
)
from tests.stats.helpers import write_table

REG = {
    "task": "regression",
    "target": "y",
    "features": [{"column": c} for c in ("x1", "x2", "cat")],
    "models": ["baseline", "linear"],
}
CLF = {
    "task": "classification",
    "target": "label",
    "features": [{"column": c} for c in ("x1", "x2", "seg")],
    "models": ["baseline", "logistic"],
    "split": {"strategy": "stratified", "seed": 5},
}


def test_regression_held_out_metrics_are_reproducible_and_independently_correct(
    tmp_path: Path,
) -> None:
    path, schema = regression_data(tmp_path)
    env1, out1 = train(tmp_path, path, schema, REG)
    env2, _ = train(tmp_path, path, schema, REG)
    # Same data + seed ⇒ same split and the same metrics.
    assert env1.result.split == env2.result.split
    assert [c.test for c in env1.result.candidates] == [c.test for c in env2.result.candidates]
    sel = selected(env1)
    assert sel.model_id == "linear"
    # Independent recomputation from the stored test predictions.
    p = out1.predictions
    assert (p["split"] == "test").all() and len(p) == env1.result.split.n_test == 120
    err = p["prediction"].to_numpy() - p["actual"].to_numpy()
    y = p["actual"].to_numpy()
    assert metric(sel.test, "mae").value == pytest.approx(np.mean(np.abs(err)), rel=1e-12)
    assert metric(sel.test, "rmse").value == pytest.approx(np.sqrt(np.mean(err**2)), rel=1e-12)
    r2 = 1 - np.sum(err**2) / np.sum((y - y.mean()) ** 2)
    assert metric(sel.test, "r2").value == pytest.approx(r2, rel=1e-12)
    # Known noise SD 0.5: held-out RMSE near it, far below the baseline.
    rmse = metric(sel.test, "rmse")
    assert 0.4 < rmse.value < 0.62
    assert rmse.ci_low < rmse.value < rmse.ci_high
    assert metric(candidate(env1, "baseline").test, "rmse").value > 5 * rmse.value
    assert env1.result.selection_rule.startswith("Lowest mean training-CV rmse")
    assert all(c.finding == "no_evidence_against" for c in env1.result.checks)
    # A different seed gives a different (recorded) split.
    other, _ = train(tmp_path, path, schema, {**REG, "split": {"seed": 7}})
    assert other.result.split.test_rows_sha256 != env1.result.split.test_rows_sha256


def test_ols_coefficients_match_independent_least_squares(tmp_path: Path) -> None:
    path, schema = regression_data(tmp_path, n=2000)
    env, out = train(tmp_path, path, schema, REG)
    coef = {r["term"]: r["coefficient"] for r in table(env, "coefficients")}
    # Rebuild the training design independently (raw units, reference level 'a').
    import duckdb

    rows = duckdb.sql(f"SELECT x1, x2, cat, y FROM read_parquet('{path.as_posix()}')").fetchall()
    test_rows = set(out.predictions["row_number"].tolist())
    tr = [r for i, r in enumerate(rows) if i not in test_rows]
    x1 = np.array([r[0] for r in tr])
    x2 = np.array([r[1] for r in tr])
    design = np.column_stack(
        [np.ones(len(tr)), x1, x2, [r[2] == "b" for r in tr], [r[2] == "c" for r in tr]]
    )
    beta = np.linalg.lstsq(design, np.array([r[3] for r in tr]), rcond=None)[0]
    # Engine coefficients are per training SD (population SD, as StandardScaler).
    assert coef["num__x1"] / x1.std() == pytest.approx(beta[1], rel=1e-9)
    assert coef["num__x2"] / x2.std() == pytest.approx(beta[2], rel=1e-9)
    assert coef["cat__cat_b"] == pytest.approx(beta[3], rel=1e-9)
    assert coef["cat__cat_c"] == pytest.approx(beta[4], rel=1e-9)
    # ... and recover the generating process.
    assert beta[1] == pytest.approx(2.0, abs=0.06)
    assert beta[2] == pytest.approx(-1.5, abs=0.03)
    assert beta[4] - beta[3] == pytest.approx(CAT_EFFECT["c"] - CAT_EFFECT["b"], abs=0.1)
    imp = table(env, "permutation_importance")
    assert imp[0]["feature"] in {"x1", "x2"} and imp[0]["mean_score_drop"] > 0


def test_collinear_design_reports_unidentifiable_coefficients(tmp_path: Path) -> None:
    path, schema = regression_data(
        tmp_path, x3=lambda y, rng: (F, (np.arange(len(y)) % 7 * 1.0).tolist())
    )
    import duckdb

    con = duckdb.connect()
    con.execute(
        f"COPY (SELECT *, 2 * x1 + 1 AS x1_copy FROM read_parquet('{path.as_posix()}')) "
        f"TO '{(tmp_path / 'col.parquet').as_posix()}' (FORMAT parquet)"
    )
    from axiom_engine.contracts.schema import ColumnSchema, DatasetSchema, LogicalType

    schema2 = DatasetSchema(
        columns=[*schema.columns, ColumnSchema(name="x1_copy", logical_type=LogicalType.FLOAT)]
    )
    env, _ = train(
        tmp_path,
        tmp_path / "col.parquet",
        schema2,
        {**REG, "features": [*REG["features"], {"column": "x1_copy"}]},
    )
    t = next(t for t in env.result.tables if t.name == "coefficients")
    assert all(r[1] is None for r in t.rows) and "rank-deficient" in (t.note or "")
    assert metric(selected(env).test, "rmse").value < 0.7  # predictions remain valid


def test_identifier_columns_are_excluded_unless_confirmed(tmp_path: Path) -> None:
    path, schema = regression_data(
        tmp_path, code=lambda y, rng: (S, [f"C{i:05d}" for i in range(len(y))])
    )
    cfg = {**REG, "features": [*REG["features"], {"column": "row_id"}, {"column": "code"}]}
    env, _ = train(tmp_path, path, schema, cfg)
    excl = {e.column: e.code for e in env.result.excluded_features}
    assert excl == {"row_id": "identifier_like", "code": "identifier_like"}
    assert {w.code for w in env.warnings} >= {"identifier_like"}
    env2, _ = train(tmp_path, path, schema, {**cfg, "keep_flagged": ["row_id"]})
    assert "row_id" in [f.column for f in env2.result.features]


def test_target_leakage_is_flagged_on_training_rows(tmp_path: Path) -> None:
    path, schema = regression_data(
        tmp_path, leak=lambda y, rng: (F, (y + rng.normal(0, 1e-3, len(y))).tolist())
    )
    env, _ = train(
        tmp_path, path, schema, {**REG, "features": [*REG["features"], {"column": "leak"}]}
    )
    assert [f.column for f in env.result.leakage_flags] == ["leak"]
    assert env.status.value == "assumption_warning"
    assert any(w.code == "possible_leakage" for w in env.warnings)
    check = next(c for c in env.result.checks if c.assumption_id == "target_leakage_screen")
    assert check.finding == "evidence_against"


def test_preprocessing_is_fitted_on_training_rows_only(tmp_path: Path) -> None:
    """Time split with a level shift in the test period: the fitted imputer/scaler statistics
    equal training-row statistics and differ from all-row statistics."""
    n = 400
    rng = np.random.default_rng(3)
    days = [dt.date(2024, 1, 1) + dt.timedelta(days=i) for i in range(n)]
    x = rng.normal(0, 1, n) + np.where(np.arange(n) >= 320, 50.0, 0.0)
    x_null = [None if i % 9 == 0 else float(v) for i, v in enumerate(x)]
    y = 1 + 0.5 * np.nan_to_num(x) + rng.normal(0, 0.1, n)
    path, schema = write_table(
        tmp_path / "t.parquet", {"day": (D, days), "x": (F, x_null), "y": (F, y.tolist())}
    )
    _env, out = train(
        tmp_path,
        path,
        schema,
        {
            "task": "regression",
            "target": "y",
            "features": [{"column": "x"}],
            "models": ["baseline", "linear"],
            "split": {"strategy": "time", "time_column": "day"},
        },
    )
    test_rows = set(out.predictions["row_number"].tolist())
    train_x = np.array([v for i, v in enumerate(x_null) if i not in test_rows and v is not None])
    all_x = np.array([v for v in x_null if v is not None])
    num = out.bundle["pipeline"]["prep"].named_transformers_["num"]
    assert num["impute"].statistics_[0] == pytest.approx(np.median(train_x), rel=1e-12)
    assert abs(np.median(all_x) - np.median(train_x)) > 1e-3
    train_imputed = np.array(
        [
            v if v is not None else np.median(train_x)
            for i, v in enumerate(x_null)
            if i not in test_rows
        ]
    )
    assert num["scale"].mean_[0] == pytest.approx(train_imputed.mean(), rel=1e-12)
    assert abs(all_x.mean() - train_imputed.mean()) > 5


def test_group_split_keeps_every_group_on_one_side(tmp_path: Path) -> None:
    path, schema = regression_data(
        tmp_path, store=lambda y, rng: (S, [f"store{i % 30}" for i in range(len(y))])
    )
    env, out = train(
        tmp_path,
        path,
        schema,
        {**REG, "split": {"strategy": "group", "group_column": "store", "cv_folds": 4}},
    )
    stores = [f"store{i % 30}" for i in range(600)]
    test_rows = set(out.predictions["row_number"].tolist())
    g_test = {stores[i] for i in test_rows}
    g_train = {stores[i] for i in range(600) if i not in test_rows}
    assert g_test and g_train and not (g_test & g_train)
    m = env.result.split
    assert (m.group_overlap, m.n_groups_train + m.n_groups_test) == (0, 30)
    assert (
        next(c for c in env.result.checks if c.assumption_id == "group_separation").finding
        == "no_evidence_against"
    )


def test_time_split_never_straddles_equal_timestamps(tmp_path: Path) -> None:
    n_days, per_day = 60, 5
    rng = np.random.default_rng(4)
    days = [dt.date(2023, 1, 1) + dt.timedelta(days=i // per_day) for i in range(n_days * per_day)]
    x = rng.normal(0, 1, len(days))
    path, schema = write_table(
        tmp_path / "t.parquet",
        {
            "day": (D, days),
            "x": (F, x.tolist()),
            "y": (F, (2 * x + rng.normal(0, 0.3, len(x))).tolist()),
        },
    )
    env, out = train(
        tmp_path,
        path,
        schema,
        {
            "task": "regression",
            "target": "y",
            "features": [{"column": "x"}],
            "models": ["baseline", "linear"],
            "split": {"strategy": "time", "time_column": "day", "test_fraction": 0.23},
        },
    )
    test_rows = set(out.predictions["row_number"].tolist())
    d_test = {days[i] for i in test_rows}
    d_train = {days[i] for i in range(len(days)) if i not in test_rows}
    assert max(d_train) < min(d_test)
    assert len(test_rows) % per_day == 0  # whole days only
    assert env.result.split.train_time_max == max(d_train).isoformat()
    assert env.result.split.test_time_min == min(d_test).isoformat()


def test_binary_classification_metrics_match_independent_formulas(tmp_path: Path) -> None:
    path, schema = classification_data(tmp_path)
    env, out = train(tmp_path, path, schema, CLF)
    sel = selected(env)
    assert sel.model_id == "logistic"
    p = out.predictions
    y = p["actual"].to_numpy() == "yes"
    yhat = p["prediction"].to_numpy() == "yes"
    score = p["p_yes"].to_numpy()
    assert np.array_equal(yhat, score >= 0.5)  # decision rule = threshold on P(yes)
    tp, fp, fn = np.sum(y & yhat), np.sum(~y & yhat), np.sum(y & ~yhat)
    prec, rec = tp / (tp + fp), tp / (tp + fn)
    r = rankdata(score)
    auc = (r[y].sum() - y.sum() * (y.sum() + 1) / 2) / (y.sum() * (~y).sum())
    t = {m.name: m.value for m in sel.test}
    assert t["accuracy"] == pytest.approx(np.mean(y == yhat), rel=1e-12)
    assert t["precision"] == pytest.approx(prec, rel=1e-12)
    assert t["recall"] == pytest.approx(rec, rel=1e-12)
    assert t["f1"] == pytest.approx(2 * prec * rec / (prec + rec), rel=1e-12)
    assert t["roc_auc"] == pytest.approx(auc, rel=1e-12)
    assert t["roc_auc"] > 0.8 and metric(candidate(env, "baseline").test, "roc_auc").value == 0.5
    cm = table(env, "confusion_matrix")
    assert sum(r["no"] + r["yes"] for r in cm) == len(p)
    assert env.result.split.class_counts["test"] == {"no": int((~y).sum()), "yes": int(y.sum())}
    # A stricter threshold predicts fewer positives.
    _env9, out9 = train(tmp_path, path, schema, {**CLF, "threshold": 0.9})
    assert (out9.predictions["prediction"] == "yes").sum() < yhat.sum()


def test_fast_bootstrap_metrics_equal_scikit_learn_definitions() -> None:
    rng = np.random.default_rng(0)
    for classes, positive in ((["a", "b"], "b"), (["a", "b", "c"], None)):
        y = rng.choice(classes, 300).astype(object)
        proba = rng.dirichlet(np.ones(len(classes)), 300)
        pred = np.asarray(classes, dtype=object)[proba.argmax(1)]
        if positive:
            pred = np.where(proba[:, 1] >= 0.5, "b", "a").astype(object)
        fast = mt.fast_classification(y, pred, proba, classes, positive)(np.arange(300))
        ref, _ = mt.classification_values(y, pred, proba, classes, positive)
        for k in ("accuracy", "balanced_accuracy", "precision", "recall", "f1"):
            assert fast[k] == pytest.approx(ref[k], rel=1e-12), k
        if positive:
            assert fast["roc_auc"] == pytest.approx(ref["roc_auc"], rel=1e-12)


def test_multiclass_classification(tmp_path: Path) -> None:
    rng = np.random.default_rng(9)
    centers = {"red": (0, 0), "green": (3, 0), "blue": (0, 3)}
    lab = rng.choice(list(centers), 450)
    xy = np.array([centers[c] for c in lab]) + rng.normal(0, 0.8, (450, 2))
    path, schema = write_table(
        tmp_path / "m.parquet",
        {"a": (F, xy[:, 0].tolist()), "b": (F, xy[:, 1].tolist()), "colour": (S, lab.tolist())},
    )
    env, _ = train(
        tmp_path,
        path,
        schema,
        {
            "task": "classification",
            "target": "colour",
            "features": [{"column": "a"}, {"column": "b"}],
            "models": ["baseline", "logistic"],
            "split": {"strategy": "stratified"},
        },
    )
    assert env.result.primary_metric == "balanced_accuracy"
    t = {m.name: m.value for m in selected(env).test}
    assert t["balanced_accuracy"] > 0.85 and t["roc_auc"] > 0.95
    assert len(table(env, "confusion_matrix")) == 3


@pytest.mark.parametrize(
    ("cfg", "code"),
    [
        ({**REG, "target": "cat", "features": [{"column": "x1"}]}, "invalid_target"),
        ({**REG, "task": "classification", "target": "y", "models": []}, "invalid_target"),
        ({**REG, "features": [{"column": "x1"}, {"column": "y"}]}, "invalid_config"),
        ({**REG, "features": [{"column": "nope"}]}, "unknown_column"),
        ({**REG, "features": [{"column": "cat", "kind": "numeric"}]}, "invalid_variable"),
        ({**REG, "models": ["xgboost"]}, "unknown_model"),
        ({**REG, "split": {"strategy": "stratified"}}, "invalid_split"),
        ({**REG, "split": {"strategy": "group"}}, "invalid_config"),
    ],
)
def test_invalid_supervised_configurations(tmp_path: Path, cfg: dict, code: str) -> None:
    path, schema = regression_data(tmp_path, n=120)
    with pytest.raises(EngineError) as exc:
        train(tmp_path, path, schema, cfg)
    assert exc.value.code == code


def test_class_problems_are_refused(tmp_path: Path) -> None:
    path, schema = write_table(
        tmp_path / "c.parquet",
        {
            "x": (F, [float((i * 37) % 11) for i in range(60)]),
            "k": (S, ["only"] * 60),
            "two": (S, ["stay"] * 30 + ["churn"] * 30),
            "rare": (S, ["a"] * 57 + ["b"] * 3),
            "d": (D, [dt.date(2024, 1, 1)] * 60),
        },
    )
    base = {
        "task": "classification",
        "features": [{"column": "x"}],
        "models": ["baseline", "logistic"],
    }
    for target, code in (
        ("k", "insufficient_classes"),
        ("two", "positive_class_required"),
        ("rare", "class_too_small"),
    ):
        with pytest.raises(EngineError) as exc:
            train(tmp_path, path, schema, {**base, "target": target})
        assert exc.value.code == code
    with pytest.raises(EngineError) as exc:
        train(tmp_path, path, schema, {**base, "target": "two", "features": [{"column": "d"}]})
    assert exc.value.code == "unsupported_feature_type"
    env, _ = train(tmp_path, path, schema, {**base, "target": "two", "positive_class": "churn"})
    assert env.result.model_card.evaluation["primary_metric"] == "roc_auc"


def test_clustering_recovers_separated_groups(tmp_path: Path) -> None:
    from sklearn.metrics import adjusted_rand_score

    rng = np.random.default_rng(11)
    truth = np.repeat([0, 1, 2], 100)
    pts = np.array([(0, 0), (10, 0), (0, 10)])[truth] + rng.normal(0, 1, (300, 2))
    path, schema = write_table(
        tmp_path / "k.parquet", {"u": (F, pts[:, 0].tolist()), "v": (F, pts[:, 1].tolist())}
    )
    env, out = train(
        tmp_path,
        path,
        schema,
        {"task": "clustering", "features": [{"column": "u"}, {"column": "v"}], "k_max": 5},
    )
    assert env.result.selected_model == "kmeans_k3"
    assert adjusted_rand_score(truth, out.predictions["cluster"]) == 1.0
    assert sum(r["rows"] for r in table(env, "cluster_profiles")) == 300
    assert selected(env).test[0].value > 0.7


def test_split_manifest_records_disjoint_cv_folds(tmp_path: Path) -> None:
    import hashlib

    path, schema = regression_data(tmp_path, n=300)
    env, out = train(tmp_path, path, schema, REG)
    m = env.result.split
    assert len(m.cv_fold_sizes) == m.cv_folds == 5
    assert all(tr + va == m.n_train for tr, va in m.cv_fold_sizes)  # KFold: each row once
    assert sum(va for _, va in m.cv_fold_sizes) == m.n_train
    assert len(set(m.cv_fold_validation_sha256)) == 5
    test_rows = np.sort(out.predictions["row_number"].to_numpy().astype(np.int64))
    assert hashlib.sha256(test_rows.tobytes()).hexdigest() == m.test_rows_sha256
