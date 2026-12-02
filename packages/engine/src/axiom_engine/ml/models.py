"""Model catalog: built-in scikit-learn estimators wrapped in leakage-safe pipelines.

Every candidate is ``Pipeline([("prep", ColumnTransformer), ("model", estimator)])``, so the
imputers, scaler and one-hot encoder are fitted by ``Pipeline.fit`` — i.e. only on whatever
rows the pipeline is fitted on (a CV training fold, or the training split). They never see
validation or test rows.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from pydantic import BaseModel, ConfigDict

from axiom_engine.contracts.ml import FeatureSpec
from axiom_engine.errors import EngineError

MAX_ONE_HOT = 50  # per feature; rarer levels share one "infrequent" column


@dataclass(frozen=True)
class ModelSpec:
    id: str
    task: str
    title: str
    description: str
    scale: bool
    build: Callable[[int, int], Any]  # (seed, n_jobs) -> estimator
    grid: dict[str, list[Any]] = field(default_factory=dict)
    baseline: bool = False
    drop_first: bool = False


class ModelTypeInfo(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: str
    task: str
    title: str
    description: str
    baseline: bool
    tuning_grid: dict[str, list[Any]]
    default: bool


def _catalog() -> list[ModelSpec]:
    from sklearn.cluster import KMeans  # noqa: PLC0415
    from sklearn.dummy import DummyClassifier, DummyRegressor  # noqa: PLC0415
    from sklearn.ensemble import (  # noqa: PLC0415
        HistGradientBoostingClassifier,
        HistGradientBoostingRegressor,
        RandomForestClassifier,
        RandomForestRegressor,
    )
    from sklearn.linear_model import LinearRegression, LogisticRegression, Ridge  # noqa: PLC0415

    return [
        ModelSpec(
            "baseline",
            "regression",
            "Baseline: training mean",
            "Predicts the training-set mean for every row. Any useful model must beat it.",
            False,
            lambda s, j: DummyRegressor(strategy="mean"),
            baseline=True,
        ),
        ModelSpec(
            "linear",
            "regression",
            "Linear regression (OLS)",
            "Ordinary least squares on standardised numeric and one-hot categorical features.",
            True,
            lambda s, j: LinearRegression(),
            drop_first=True,
        ),
        ModelSpec(
            "ridge",
            "regression",
            "Ridge regression",
            "L2-penalised linear regression; the penalty (alpha) is tuned by training-only CV when tuning is on.",
            True,
            lambda s, j: Ridge(alpha=1.0),
            grid={"alpha": [0.01, 0.1, 1.0, 10.0, 100.0]},
        ),
        ModelSpec(
            "random_forest",
            "regression",
            "Random forest",
            "100 bagged regression trees (seeded; min 5 rows per leaf); captures non-linearities and interactions.",
            False,
            lambda s, j: RandomForestRegressor(
                n_estimators=100, min_samples_leaf=5, random_state=s, n_jobs=j
            ),
            grid={"max_depth": [None, 12], "min_samples_leaf": [1, 5, 20]},
        ),
        ModelSpec(
            "gradient_boosting",
            "regression",
            "Gradient boosting (histogram)",
            "200 boosting iterations of shallow trees on binned features (seeded, no early stopping); scales to large data.",
            False,
            lambda s, j: HistGradientBoostingRegressor(
                max_iter=200, early_stopping=False, random_state=s
            ),
            grid={"learning_rate": [0.05, 0.1, 0.2], "max_leaf_nodes": [15, 31, 63]},
        ),
        ModelSpec(
            "baseline",
            "classification",
            "Baseline: class prior",
            "Predicts the most frequent training class; probabilities equal training class shares.",
            False,
            lambda s, j: DummyClassifier(strategy="prior"),
            baseline=True,
        ),
        ModelSpec(
            "logistic",
            "classification",
            "Logistic regression",
            "L2-regularised logistic regression (C=1; multinomial for >2 classes) on standardised features.",
            True,
            lambda s, j: LogisticRegression(C=1.0, max_iter=5000),
            grid={"C": [0.01, 0.1, 1.0, 10.0, 100.0]},
        ),
        ModelSpec(
            "random_forest",
            "classification",
            "Random forest",
            "100 bagged classification trees (seeded; min 5 rows per leaf).",
            False,
            lambda s, j: RandomForestClassifier(
                n_estimators=100, min_samples_leaf=5, random_state=s, n_jobs=j
            ),
            grid={"max_depth": [None, 12], "min_samples_leaf": [1, 5, 20]},
        ),
        ModelSpec(
            "gradient_boosting",
            "classification",
            "Gradient boosting (histogram)",
            "200 boosting iterations of shallow trees on binned features (seeded, no early stopping); scales to large data.",
            False,
            lambda s, j: HistGradientBoostingClassifier(
                max_iter=200, early_stopping=False, random_state=s
            ),
            grid={"learning_rate": [0.05, 0.1, 0.2], "max_leaf_nodes": [15, 31, 63]},
        ),
        ModelSpec(
            "kmeans",
            "clustering",
            "k-means",
            "k-means (k-means++ initialisation, 10 seeded restarts) on standardised features.",
            True,
            lambda s, j: KMeans(n_clusters=2, n_init=10, random_state=s),
        ),
    ]


DEFAULT_MODELS = {
    "regression": ["baseline", "linear", "gradient_boosting"],
    "classification": ["baseline", "logistic", "gradient_boosting"],
    "clustering": ["kmeans"],
}


def get_spec(task: str, model_id: str) -> ModelSpec:
    for spec in _catalog():
        if spec.task == task and spec.id == model_id:
            return spec
    raise EngineError(
        "unknown_model", f"Unknown {task} model '{model_id[:64]}'.", {"model": model_id[:64]}
    )


def resolve_models(task: str, requested: list[str]) -> list[ModelSpec]:
    ids = list(dict.fromkeys(requested or DEFAULT_MODELS[task]))
    if "baseline" not in ids:
        ids.insert(0, "baseline")  # a baseline is always evaluated
    return [get_spec(task, m) for m in ids]


def model_types() -> list[ModelTypeInfo]:
    return [
        ModelTypeInfo(
            id=s.id,
            task=s.task,
            title=s.title,
            description=s.description,
            baseline=s.baseline,
            tuning_grid=s.grid,
            default=s.id in DEFAULT_MODELS.get(s.task, []),
        )
        for s in _catalog()
    ]


def preprocessor(features: list[FeatureSpec], scale: bool, *, drop_first: bool = False) -> Any:
    """``drop_first`` (OLS only) drops each feature's first level so coefficients are
    identifiable against a reference level; penalised and tree models keep every level."""
    from sklearn.compose import ColumnTransformer  # noqa: PLC0415
    from sklearn.impute import SimpleImputer  # noqa: PLC0415
    from sklearn.pipeline import Pipeline  # noqa: PLC0415
    from sklearn.preprocessing import OneHotEncoder, StandardScaler  # noqa: PLC0415

    num = [f.column for f in features if f.kind == "numeric"]
    cat = [f.column for f in features if f.kind == "categorical"]
    parts = []
    if num:
        steps: list[tuple[str, Any]] = [
            (
                "impute",
                SimpleImputer(strategy="median", add_indicator=True, keep_empty_features=False),
            )
        ]
        if scale:
            steps.append(("scale", StandardScaler()))
        parts.append(("num", Pipeline(steps), num))
    if cat:
        parts.append(
            (
                "cat",
                Pipeline(
                    [
                        ("impute", SimpleImputer(strategy="constant", fill_value="(missing)")),
                        (
                            "onehot",
                            OneHotEncoder(
                                handle_unknown="infrequent_if_exist",
                                max_categories=MAX_ONE_HOT,
                                sparse_output=False,
                                drop="first" if drop_first else None,
                            ),
                        ),
                    ]
                ),
                cat,
            )
        )
    return ColumnTransformer(parts, remainder="drop", verbose_feature_names_out=True)


def preprocessing_description(features: list[FeatureSpec]) -> list[str]:
    out = []
    if any(f.kind == "numeric" for f in features):
        out.append(
            "Numeric features: missing (NULL, NaN, ±inf) imputed with the training median plus a "
            "missing-indicator column; standardised (training mean/SD) for linear models and k-means."
        )
    if any(f.kind == "categorical" for f in features):
        out.append(
            f"Categorical features: missing coded as '(missing)'; one-hot encoded with at most "
            f"{MAX_ONE_HOT} columns per feature (rarer levels grouped as infrequent). Categories "
            "unseen in training are encoded with the infrequent column when one exists, else as all-zero."
        )
    out.append(
        "All preprocessing is part of the fitted pipeline: in cross-validation it is re-fitted on "
        "each training fold; the final model's preprocessing is fitted on the training split only."
    )
    return out


def build_pipeline(spec: ModelSpec, features: list[FeatureSpec], seed: int, n_jobs: int) -> Any:
    from sklearn.pipeline import Pipeline  # noqa: PLC0415

    prep = preprocessor(features, spec.scale, drop_first=spec.drop_first)
    return Pipeline([("prep", prep), ("model", spec.build(seed, n_jobs))])
