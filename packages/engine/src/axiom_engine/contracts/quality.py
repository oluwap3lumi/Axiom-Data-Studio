"""Data-quality contracts (method ``quality.basic`` v1). See docs/methods/quality-basic.md."""

from __future__ import annotations

from enum import StrEnum

from pydantic import BaseModel, ConfigDict, Field, model_validator

from axiom_engine.contracts.envelope import EnvelopeBase
from axiom_engine.contracts.profile import Scalar

QUALITY_METHOD_ID = "quality.basic"
QUALITY_METHOD_VERSION = 1
IMPORT_RULE_ID = "import_type_conformance"


class RuleKind(StrEnum):
    NOT_NULL = "not_null"
    UNIQUE = "unique"
    RANGE = "range"
    ALLOWED_VALUES = "allowed_values"


class RuleStatus(StrEnum):
    PASSED = "passed"
    FAILED = "failed"
    NOT_EVALUATED = "not_evaluated"


class QualityRule(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: str = Field(min_length=1, max_length=64, pattern=r"^[A-Za-z0-9_.-]+$")
    kind: RuleKind
    columns: list[str] = Field(min_length=1, max_length=10)
    min: float | str | None = Field(default=None, description="range: lower bound")
    max: float | str | None = Field(default=None, description="range: upper bound")
    inclusive: bool = Field(default=True, description="range: bounds are inclusive")
    allowed: list[str] | None = Field(default=None, max_length=500)
    max_failure_rate: float = Field(
        default=0.0, ge=0.0, le=1.0, description="Rule passes if failure rate <= this"
    )

    @model_validator(mode="after")
    def _check(self) -> QualityRule:
        if self.kind is not RuleKind.UNIQUE and len(self.columns) != 1:
            raise ValueError(f"{self.kind.value} rules take exactly one column")
        if len(set(self.columns)) != len(self.columns):
            raise ValueError("columns must be distinct")
        if self.kind is RuleKind.RANGE:
            if self.min is None and self.max is None:
                raise ValueError("range rules need min and/or max")
        elif self.min is not None or self.max is not None:
            raise ValueError("min/max are only valid for range rules")
        if self.kind is RuleKind.ALLOWED_VALUES:
            if not self.allowed:
                raise ValueError("allowed_values rules need a non-empty allowed list")
        elif self.allowed is not None:
            raise ValueError("allowed is only valid for allowed_values rules")
        return self


class QualityConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    rules: list[QualityRule] = Field(default_factory=list, max_length=100)
    evidence_limit: int = Field(default=20, ge=1, le=100)

    @model_validator(mode="after")
    def _unique_ids(self) -> QualityConfig:
        ids = [r.id for r in self.rules]
        if len(set(ids)) != len(ids) or IMPORT_RULE_ID in ids:
            raise ValueError(f"rule ids must be unique and not '{IMPORT_RULE_ID}'")
        return self


class EvidenceRow(BaseModel):
    model_config = ConfigDict(extra="forbid")

    row_number: int | None = Field(description="1-based snapshot row; None for source lines")
    values: dict[str, Scalar]


class RuleResult(BaseModel):
    model_config = ConfigDict(extra="forbid")

    rule_id: str
    kind: str
    columns: list[str]
    description: str
    status: RuleStatus
    n_evaluated: int = Field(description="Denominator: rows the rule was evaluated on")
    n_excluded: int = Field(default=0, description="Rows excluded from evaluation (see note)")
    n_failed: int = Field(description="Rows violating the rule")
    failure_rate: float | None
    max_failure_rate: float
    undefined_reason: str | None = None
    note: str | None = None
    details: dict[str, int] = Field(default_factory=dict)
    evidence: list[EvidenceRow] = Field(default_factory=list)
    evidence_truncated: bool = False


class QualityReport(BaseModel):
    model_config = ConfigDict(extra="forbid")

    row_count: int
    results: list[RuleResult]
    passed: int
    failed: int
    not_evaluated: int


class QualityEnvelope(EnvelopeBase):
    result: QualityReport
