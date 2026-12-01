"""Dataset profile contracts (method ``profile.basic`` v1).

Conventions (also documented in docs/methods/profile-basic.md):

* ``distinct_count`` counts distinct *non-null* values.
* Numeric statistics are computed on finite values only; NaN, +inf and -inf are counted
  separately and excluded from mean/std/quantiles/histograms.
* ``std``/``variance`` use the sample convention (denominator n-1).
* Quantiles use linear interpolation between order statistics (Hyndman & Fan type 7).
* JSON-safe scalars: decimals, integers beyond +/-(2**53-1), dates and timestamps are
  rendered as strings to avoid precision loss in JavaScript clients.
* A ``None`` statistic always has an entry in ``undefined`` explaining why.
"""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from axiom_engine.contracts.envelope import EnvelopeBase, Notice
from axiom_engine.contracts.schema import LogicalType

Scalar = int | float | str | bool | None

PROFILE_METHOD_ID = "profile.basic"
PROFILE_METHOD_VERSION = 1


class ProfileConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    mode: Literal["exact", "sample"] = Field(
        default="exact",
        description="exact = all rows; sample = seeded reservoir sample (explicit metadata).",
    )
    sample_size: int = Field(default=100_000, ge=1_000, le=10_000_000)
    seed: int = Field(default=42, ge=0, le=2**31 - 1)
    top_k: int = Field(default=20, ge=1, le=100)
    histogram_bins: int = Field(default=20, ge=1, le=100)
    correlation_max_columns: int = Field(default=20, ge=2, le=50)


class QuantileValue(BaseModel):
    model_config = ConfigDict(extra="forbid")

    p: float
    value: float | None


class Histogram(BaseModel):
    model_config = ConfigDict(extra="forbid")

    method: Literal["equal_width"] = "equal_width"
    bin_edges: list[float] = Field(description="len(counts)+1 edges; last bin is closed.")
    counts: list[int]
    n: int


class BoxSummary(BaseModel):
    model_config = ConfigDict(extra="forbid")

    q1: float
    median: float
    q3: float
    iqr: float
    lower_fence: float
    upper_fence: float
    whisker_low: float
    whisker_high: float
    outlier_low_count: int
    outlier_high_count: int
    fence_rule: str = "1.5 * IQR beyond Q1/Q3"


class NumericSummary(BaseModel):
    model_config = ConfigDict(extra="forbid")

    finite_count: int
    nan_count: int
    pos_inf_count: int
    neg_inf_count: int
    zero_count: int
    negative_count: int
    min: Scalar
    max: Scalar
    mean: float | None
    std: float | None
    variance: float | None
    quantiles: list[QuantileValue]
    histogram: Histogram | None
    box: BoxSummary | None
    undefined: dict[str, str] = Field(default_factory=dict)


class ValueCount(BaseModel):
    model_config = ConfigDict(extra="forbid")

    value: Scalar
    count: int


class CategoricalSummary(BaseModel):
    model_config = ConfigDict(extra="forbid")

    top_values: list[ValueCount] = Field(description="Most frequent non-null values, ties by value")
    other_count: int = Field(description="Non-null rows not covered by top_values")
    top_k: int
    empty_string_count: int | None = None
    whitespace_only_count: int | None = None
    min_length: int | None = None
    max_length: int | None = None


class BooleanSummary(BaseModel):
    model_config = ConfigDict(extra="forbid")

    true_count: int
    false_count: int


class TemporalSummary(BaseModel):
    model_config = ConfigDict(extra="forbid")

    min: str | None
    max: str | None


class ColumnProfile(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str
    logical_type: LogicalType
    unit: str | None
    non_null_count: int
    null_count: int
    null_rate: float | None
    distinct_count: int
    numeric: NumericSummary | None = None
    categorical: CategoricalSummary | None = None
    boolean: BooleanSummary | None = None
    temporal: TemporalSummary | None = None
    warnings: list[Notice] = Field(default_factory=list)
    undefined: dict[str, str] = Field(default_factory=dict)


class CorrelationPair(BaseModel):
    model_config = ConfigDict(extra="forbid")

    x: str
    y: str
    r: float | None
    n_pairs: int
    undefined_reason: str | None = None


class CorrelationSummary(BaseModel):
    model_config = ConfigDict(extra="forbid")

    method: Literal["pearson"] = "pearson"
    pairing: Literal["pairwise_complete_finite"] = "pairwise_complete_finite"
    columns: list[str]
    pairs: list[CorrelationPair]
    omitted_columns: list[str] = Field(default_factory=list)


class DatasetProfile(BaseModel):
    model_config = ConfigDict(extra="forbid")

    row_count: int = Field(description="Rows in the full dataset version (always exact)")
    profiled_row_count: int = Field(description="Rows the statistics were computed on")
    column_count: int
    duplicate_row_count: int = Field(
        description="Profiled rows identical to an earlier profiled row across all columns "
        "(nulls compare equal)."
    )
    columns: list[ColumnProfile]
    correlation: CorrelationSummary | None


class ProfileEnvelope(EnvelopeBase):
    result: DatasetProfile


class ScatterResult(BaseModel):
    """Bounded point sample for a scatter plot of two numeric columns."""

    model_config = ConfigDict(extra="forbid")

    x: str
    y: str
    n_pairs: int = Field(description="Rows where both values are finite (exact)")
    points: list[tuple[float, float]]
    sampled: bool
    sampling_method: str | None
    sample_seed: int | None
    max_points: int
