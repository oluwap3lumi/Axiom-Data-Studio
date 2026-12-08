"""Statistical method registry metadata and the standardized statistical result contract.

Design rules (AGENTS.md, statistical integrity):
* Fields that are scientifically irrelevant to a method are simply absent/empty — never
  filled with placeholders. Undefined values are ``None`` with an explicit reason.
* Every number comes from an engine computation over an immutable input (digest recorded).
* Interpretation text is generated from computed values with conservative wording; it never
  claims causation, "proves" a null hypothesis, or equates significance with importance.
"""

from __future__ import annotations

from enum import StrEnum
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, JsonValue

from axiom_engine.contracts.envelope import EnvelopeBase, SemanticStatus
from axiom_engine.contracts.schema import LogicalType


class MeasurementScale(StrEnum):
    """Stevens' levels of measurement plus binary. Declared by the user, never guessed for
    ordinal data (an integer column can be a count, a rating or an identifier)."""

    NOMINAL = "nominal"
    ORDINAL = "ordinal"
    INTERVAL = "interval"
    RATIO = "ratio"
    BINARY = "binary"


DEFAULT_SCALE: dict[LogicalType, MeasurementScale] = {
    LogicalType.STRING: MeasurementScale.NOMINAL,
    LogicalType.BOOLEAN: MeasurementScale.BINARY,
    LogicalType.INTEGER: MeasurementScale.RATIO,
    LogicalType.FLOAT: MeasurementScale.RATIO,
    LogicalType.DECIMAL: MeasurementScale.RATIO,
    LogicalType.DATE: MeasurementScale.INTERVAL,
    LogicalType.TIMESTAMP: MeasurementScale.INTERVAL,
    LogicalType.TIMESTAMP_TZ: MeasurementScale.INTERVAL,
}

MethodFamily = Literal[
    "descriptive",
    "diagnostic",
    "inferential",
    "predictive",
    "causal",
    "mechanistic",
    "qualitative",
    "prescriptive",
]


class VariableRole(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str
    description: str
    scales: list[MeasurementScale]
    min_count: int = 1
    max_count: int | None = 1


class Assumption(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: str
    statement: str
    assessable: bool = Field(description="Whether Axiom runs a diagnostic for it")
    diagnostic: str | None = None


class Reference(BaseModel):
    model_config = ConfigDict(extra="forbid")

    citation: str
    url: str | None = None


class MethodInfo(BaseModel):
    """Declarative registry entry (served to the UI and the method advisor)."""

    model_config = ConfigDict(extra="forbid")

    id: str
    version: int
    family: MethodFamily
    title: str
    purpose: str
    roles: list[VariableRole]
    parameters_schema: dict[str, JsonValue]
    assumptions: list[Assumption]
    sample_requirements: str
    missing_policy: str
    computation: str = Field(description="Exactness, complexity and memory notes")
    outputs: list[str]
    interpretation_rules: list[str]
    limitations: list[str]
    references: list[Reference]
    library: str
    workflow_node_type: str


# --- result contract ------------------------------------------------------------------
class VariableRef(BaseModel):
    """A dataset column in a role, with an optional user-declared measurement scale."""

    model_config = ConfigDict(extra="forbid")

    column: str = Field(min_length=1, max_length=128)
    scale: MeasurementScale | None = None


class Exclusion(BaseModel):
    model_config = ConfigDict(extra="forbid")

    reason: str
    count: int


class SampleAccounting(BaseModel):
    model_config = ConfigDict(extra="forbid")

    n_rows: int = Field(description="Rows in the input table")
    n_used: int = Field(description="Rows/observations used by the computation")
    exclusions: list[Exclusion] = Field(default_factory=list)
    missing_policy: str


class Hypotheses(BaseModel):
    model_config = ConfigDict(extra="forbid")

    null: str
    alternative: str
    tail: Literal["two-sided", "less", "greater"]


class TestStatistic(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str
    statistic: float | None
    df: float | None = None
    df2: float | None = None
    p_value: float | None = None
    p_adjusted: float | None = None
    adjustment: str | None = None
    exact: bool | None = None
    undefined_reason: str | None = None


class Estimate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str
    value: float | None
    se: float | None = None
    ci_low: float | None = None
    ci_high: float | None = None
    ci_level: float | None = None
    ci_method: str | None = None
    unit: str | None = None
    undefined_reason: str | None = None


class EffectSize(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str
    value: float | None
    ci_low: float | None = None
    ci_high: float | None = None
    ci_level: float | None = None
    ci_method: str | None = None
    definition: str
    undefined_reason: str | None = None


class AssumptionCheck(BaseModel):
    """Evidence about an assumption. A check never 'proves' an assumption holds."""

    model_config = ConfigDict(extra="forbid")

    assumption_id: str
    method: str
    statistic: float | None = None
    p_value: float | None = None
    finding: Literal["no_evidence_against", "evidence_against", "not_assessed", "violated"]
    note: str


class ResultTable(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str
    columns: list[str]
    rows: list[list[JsonValue]]
    truncated: bool = False
    note: str | None = None


class StatisticalResult(BaseModel):
    model_config = ConfigDict(extra="forbid")

    analysis_kind: str
    variables: dict[str, list[str]]
    sample: SampleAccounting
    alpha: float | None = None
    hypotheses: Hypotheses | None = None
    tests: list[TestStatistic] = Field(default_factory=list)
    estimates: list[Estimate] = Field(default_factory=list)
    effect_sizes: list[EffectSize] = Field(default_factory=list)
    tables: list[ResultTable] = Field(default_factory=list)
    assumption_checks: list[AssumptionCheck] = Field(default_factory=list)
    interpretation: list[str] = Field(default_factory=list)
    charts: dict[str, JsonValue] = Field(default_factory=dict, description="Bounded chart data")
    semantic_status: SemanticStatus | None = Field(
        None, description="Set by methods that can end without an estimate (e.g. not_identified)"
    )
    duration_ms: int | None = None


class StatEnvelope(EnvelopeBase):
    result: StatisticalResult
