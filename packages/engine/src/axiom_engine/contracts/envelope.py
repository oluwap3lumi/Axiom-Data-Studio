"""Analysis result envelope (Build.md §4.2).

Every analytical method returns the same logical structure. Undefined values are ``None``
plus an explicit reason; they are never fabricated as zero.
"""

from __future__ import annotations

from enum import StrEnum

from pydantic import BaseModel, ConfigDict, Field, JsonValue


class SemanticStatus(StrEnum):
    """Outcome of the *method*, separate from job lifecycle state."""

    SUCCEEDED = "succeeded"
    INVALID_INPUT = "invalid_input"
    ASSUMPTION_WARNING = "assumption_warning"
    NOT_IDENTIFIED = "not_identified"
    INFEASIBLE = "infeasible"


class MethodRef(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: str
    version: int
    library: str
    library_version: str


class InputRef(BaseModel):
    model_config = ConfigDict(extra="forbid")

    dataset_version_id: str | None = None
    artifact_digest: str


class Population(BaseModel):
    model_config = ConfigDict(extra="forbid")

    n_total: int | None = None
    n_used: int | None = None
    n_excluded: int | None = None
    exact: bool = True
    sampling_method: str | None = None
    sample_seed: int | None = None


class Notice(BaseModel):
    """A warning, limitation or diagnostic with a stable code."""

    model_config = ConfigDict(extra="forbid")

    code: str
    message: str
    column: str | None = None


class Provenance(BaseModel):
    model_config = ConfigDict(extra="forbid")

    seed: int | None = None
    environment_hash: str
    environment: dict[str, str]
    run_id: str | None = None


class EnvelopeBase(BaseModel):
    """Common envelope fields; concrete envelopes add a typed ``result`` body."""

    model_config = ConfigDict(extra="forbid")

    schema_version: int = 1
    method: MethodRef
    status: SemanticStatus
    inputs: list[InputRef]
    parameters: dict[str, JsonValue]
    population: Population
    diagnostics: list[Notice] = Field(default_factory=list)
    assumptions: list[str] = Field(default_factory=list)
    warnings: list[Notice] = Field(default_factory=list)
    limitations: list[str] = Field(default_factory=list)
    provenance: Provenance
