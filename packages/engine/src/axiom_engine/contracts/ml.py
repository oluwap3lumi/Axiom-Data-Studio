"""Predictive analytics contracts (P4): training configurations, the model result envelope,
model cards and prediction reports.

Integrity rules (AGENTS.md, prediction):
* preprocessing is fitted only on training data (inside each cross-validation fold);
* model selection uses training-only cross-validation, never the held-out test set;
* test metrics are computed once, on rows the selection never saw, and are labelled as such;
* every model is compared with a baseline; undefined metrics are ``None`` with a reason.
"""

from __future__ import annotations

from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, JsonValue, model_validator

from axiom_engine.contracts.envelope import EnvelopeBase
from axiom_engine.contracts.stats import AssumptionCheck, ResultTable, SampleAccounting

Task = Literal["regression", "classification", "clustering", "forecast"]
FeatureKind = Literal["auto", "numeric", "categorical"]


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


# --- configurations ---------------------------------------------------------------------
class FeatureRef(_Strict):
    column: str = Field(min_length=1, max_length=128)
    kind: FeatureKind = Field(
        "auto",
        description="auto: numeric columns are numeric, everything else categorical. "
        "Declare 'categorical' for numeric codes (e.g. region numbers).",
    )


class SplitConfig(_Strict):
    strategy: Literal["random", "stratified", "group", "time"] = Field(
        "random",
        description="random: shuffled rows; stratified: class proportions kept (classification); "
        "group: no group appears in both train and test; time: test rows are strictly later.",
    )
    test_fraction: float = Field(0.2, ge=0.1, le=0.5)
    cv_folds: int = Field(5, ge=2, le=10, description="Cross-validation folds on training rows")
    group_column: str | None = Field(None, max_length=128)
    time_column: str | None = Field(None, max_length=128)
    seed: int = Field(42, ge=0, le=2**32 - 1)

    @model_validator(mode="after")
    def _needs(self) -> SplitConfig:
        if self.strategy == "group" and not self.group_column:
            raise ValueError("a group split needs group_column")
        if self.strategy == "time" and not self.time_column:
            raise ValueError("a time split needs time_column")
        return self


class SupervisedConfig(_Strict):
    task: Literal["regression", "classification"]
    name: str | None = Field(None, max_length=120)
    purpose: str | None = Field(None, max_length=500, description="Recorded in the model card")
    target: str = Field(min_length=1, max_length=128)
    features: list[FeatureRef] = Field(min_length=1, max_length=200)
    models: list[str] = Field(
        default_factory=list,
        max_length=6,
        description="Candidate model ids (empty = baseline + linear/logistic + random forest)",
    )
    split: SplitConfig = Field(default_factory=SplitConfig)
    tuning: Literal["none", "grid"] = Field(
        "none", description="grid: small fixed grids tuned by cross-validation on training rows"
    )
    positive_class: str | None = Field(
        None, max_length=200, description="Binary classification: the event class"
    )
    threshold: float = Field(0.5, gt=0, lt=1, description="Binary decision threshold")
    keep_flagged: list[str] = Field(
        default_factory=list,
        max_length=200,
        description="Columns flagged as identifier-like that you confirm are real features",
    )


class ClusteringConfig(_Strict):
    task: Literal["clustering"]
    name: str | None = Field(None, max_length=120)
    purpose: str | None = Field(None, max_length=500)
    features: list[FeatureRef] = Field(min_length=1, max_length=200)
    k: int | None = Field(None, ge=2, le=20, description="Fixed number of clusters")
    k_max: int = Field(8, ge=2, le=20, description="When k is empty: evaluate k = 2..k_max")
    seed: int = Field(42, ge=0, le=2**32 - 1)
    keep_flagged: list[str] = Field(default_factory=list, max_length=200)


class EtsOptions(_Strict):
    trend: Literal["none", "add"] = "none"
    damped: bool = False
    seasonal: Literal["none", "add", "mul"] = "add"


class ArimaOptions(_Strict):
    order: tuple[int, int, int] = (1, 1, 1)
    seasonal_order: tuple[int, int, int] = (0, 0, 0)

    @model_validator(mode="after")
    def _bounds(self) -> ArimaOptions:
        if any(not 0 <= v <= 3 for v in (*self.order, *self.seasonal_order)):
            raise ValueError("ARIMA orders must be between 0 and 3")
        return self


class BacktestConfig(_Strict):
    origins: int = Field(5, ge=1, le=50, description="Rolling forecast origins")
    step: int | None = Field(None, ge=1, le=366, description="Periods between origins")


ForecastModel = Literal["naive", "seasonal_naive", "ets", "arima"]
DEFAULT_FORECAST_MODELS: tuple[ForecastModel, ...] = ("naive", "seasonal_naive", "ets")


class ForecastConfig(_Strict):
    task: Literal["forecast"]
    name: str | None = Field(None, max_length=120)
    purpose: str | None = Field(None, max_length=500)
    time_column: str = Field(min_length=1, max_length=128)
    value_column: str = Field(min_length=1, max_length=128)
    frequency: Literal["auto", "hour", "day", "week", "month", "quarter", "year"] = "auto"
    aggregation: Literal["none", "sum", "mean"] = Field(
        "none", description="Aggregate raw rows to one value per period (requires a frequency)"
    )
    empty_periods: Literal["refuse", "zero"] = Field(
        "refuse", description="zero: only for summed quantities where no rows means zero"
    )
    season_length: int | None = Field(None, ge=2, le=366)
    horizon: int = Field(12, ge=1, le=366)
    models: list[ForecastModel] = Field(
        default_factory=lambda: list(DEFAULT_FORECAST_MODELS), min_length=1
    )
    ets: EtsOptions = Field(default_factory=EtsOptions)
    arima: ArimaOptions = Field(default_factory=ArimaOptions)
    backtest: BacktestConfig = Field(default_factory=BacktestConfig)
    interval_level: float = Field(0.95, ge=0.5, le=0.99)

    @model_validator(mode="after")
    def _consistent(self) -> ForecastConfig:
        if self.aggregation != "none" and self.frequency == "auto":
            raise ValueError("aggregation needs an explicit frequency")
        if self.empty_periods == "zero" and self.aggregation != "sum":
            raise ValueError("empty_periods='zero' is only valid with aggregation='sum'")
        return self


TrainingConfig = Annotated[
    SupervisedConfig | ClusteringConfig | ForecastConfig, Field(discriminator="task")
]


class TrainingRequest(_Strict):
    config: TrainingConfig


# --- results ----------------------------------------------------------------------------
class MetricValue(_Strict):
    name: str
    value: float | None
    higher_is_better: bool
    sd: float | None = Field(None, description="Across cross-validation folds")
    ci_low: float | None = None
    ci_high: float | None = None
    ci_level: float | None = None
    ci_method: str | None = None
    undefined_reason: str | None = None


class CandidateResult(_Strict):
    model_id: str
    title: str
    library: str
    params: dict[str, JsonValue]
    tuned_params: dict[str, JsonValue] | None = None
    cv: list[MetricValue] = Field(default_factory=list, description="Training-only CV")
    test: list[MetricValue] = Field(default_factory=list, description="Held-out test rows")
    selected: bool = False
    is_baseline: bool = False
    fit_seconds: float | None = None
    failed_reason: str | None = None


class SplitManifest(_Strict):
    strategy: str
    seed: int
    test_fraction: float
    n_train: int
    n_test: int
    cv_folds: int
    cv_strategy: str
    cv_fold_sizes: list[tuple[int, int]] = Field(
        default_factory=list, description="(training rows, validation rows) per CV fold"
    )
    cv_fold_validation_sha256: list[str] = Field(
        default_factory=list, description="sha256 of each fold's validation row ids"
    )
    group_column: str | None = None
    time_column: str | None = None
    n_groups_train: int | None = None
    n_groups_test: int | None = None
    group_overlap: int | None = None
    train_time_max: str | None = None
    test_time_min: str | None = None
    train_rows_sha256: str
    test_rows_sha256: str
    class_counts: dict[str, dict[str, int]] | None = None


class FeatureSpec(_Strict):
    column: str
    kind: Literal["numeric", "categorical"]
    logical_type: str


class ExcludedFeature(_Strict):
    column: str
    code: str
    reason: str


class LeakageFlag(_Strict):
    column: str
    check: str
    value: float | None
    note: str


class ModelCard(_Strict):
    name: str
    purpose: str | None
    task: Task
    target: str | None
    features: list[str]
    training_data: dict[str, JsonValue]
    evaluation: dict[str, JsonValue]
    selected_model: str | None
    baseline: dict[str, JsonValue] | None
    limitations: list[str]
    out_of_scope: list[str]
    environment: dict[str, str]


class ModelResult(_Strict):
    task: Task
    target: str | None = None
    features: list[FeatureSpec] = Field(default_factory=list)
    excluded_features: list[ExcludedFeature] = Field(default_factory=list)
    leakage_flags: list[LeakageFlag] = Field(default_factory=list)
    sample: SampleAccounting
    split: SplitManifest | None = None
    preprocessing: list[str] = Field(default_factory=list)
    candidates: list[CandidateResult] = Field(default_factory=list)
    selection_rule: str
    selected_model: str | None = None
    primary_metric: str | None = None
    checks: list[AssumptionCheck] = Field(default_factory=list)
    tables: list[ResultTable] = Field(default_factory=list)
    charts: dict[str, JsonValue] = Field(default_factory=dict)
    interpretation: list[str] = Field(default_factory=list)
    model_card: ModelCard
    duration_ms: int | None = None


class ModelEnvelope(EnvelopeBase):
    result: ModelResult


class PredictionReport(_Strict):
    """What happened when a stored model scored a dataset version."""

    model_version_id: str | None = None
    n_rows: int
    n_scored: int
    output_columns: list[str]
    missing_values: dict[str, int] = Field(description="Per feature: values imputed")
    unknown_categories: dict[str, int] = Field(
        description="Per categorical feature: values not seen in training (encoded as unseen)"
    )
    type_changes: list[str] = Field(default_factory=list)
    warnings: list[str] = Field(default_factory=list)
