"""Prescriptive analytics contracts (P6): optimisation models, solver results, uncertainty.

A model is explicit data: named variables (continuous/integer/binary, bounds, unit), a
linear objective (min/max) and linear constraints, each with a unit and optional evidence
references (where a coefficient came from). Nothing is evaluated from text.

Integrity rules:
* a decision vector is returned only for ``optimal`` or ``feasible`` (time limit with an
  incumbent) results that also pass Axiom's own feasibility check; otherwise it is null;
* ``feasible`` results always carry the incumbent's objective, the best bound and the gap;
* uncertainty results report the seed, sample size and Monte Carlo error; they describe the
  stated assumptions, not guaranteed outcomes.
"""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, JsonValue, model_validator

NAME = r"^[A-Za-z_][A-Za-z0-9_]{0,63}$"
MAX_VARIABLES = 5_000
MAX_CONSTRAINTS = 5_000


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class EvidenceRef(_Strict):
    """Where a number came from. Ids are checked against the project by the API."""

    kind: Literal["note", "dataset_version", "analysis_result", "model_version", "decision_run"]
    ref_id: str | None = Field(None, max_length=64)
    note: str = Field("", max_length=1000)


class Variable(_Strict):
    name: str = Field(pattern=NAME)
    kind: Literal["continuous", "integer", "binary"] = "continuous"
    lower: float | None = Field(0.0, description="None = unbounded below")
    upper: float | None = Field(None, description="None = unbounded above")
    unit: str = Field("", max_length=40)
    description: str = Field("", max_length=500)

    @model_validator(mode="after")
    def _bounds(self) -> Variable:
        if self.kind == "binary":  # narrow to [0, 1]; a fixed 0 (e.g. unavailable) stays 0
            self.lower = max(0.0, self.lower if self.lower is not None else 0.0)
            self.upper = min(1.0, self.upper if self.upper is not None else 1.0)
        if self.lower is not None and self.upper is not None and self.lower > self.upper:
            raise ValueError(f"variable {self.name}: lower bound above upper bound")
        return self


class Objective(_Strict):
    sense: Literal["min", "max"]
    terms: dict[str, float] = Field(description="variable name → coefficient")
    constant: float = 0.0
    unit: str = Field("", max_length=40)
    description: str = Field("", max_length=500)
    evidence: list[EvidenceRef] = Field(default_factory=list, max_length=20)


class Constraint(_Strict):
    name: str = Field(pattern=NAME)
    terms: dict[str, float]
    op: Literal["<=", ">=", "=="]
    rhs: float
    unit: str = Field("", max_length=40)
    description: str = Field("", max_length=500)
    evidence: list[EvidenceRef] = Field(default_factory=list, max_length=20)


class OptimizationModel(_Strict):
    name: str = Field(min_length=1, max_length=120)
    description: str = Field("", max_length=2000)
    objective: Objective
    variables: list[Variable] = Field(min_length=1, max_length=MAX_VARIABLES)
    constraints: list[Constraint] = Field(default_factory=list, max_length=MAX_CONSTRAINTS)
    assumptions: list[str] = Field(
        default_factory=list, max_length=50, description="Stated by the modeller"
    )

    @model_validator(mode="after")
    def _references(self) -> OptimizationModel:
        names = [v.name for v in self.variables]
        if len(set(names)) != len(names):
            raise ValueError("variable names must be unique")
        cnames = [c.name for c in self.constraints]
        if len(set(cnames)) != len(cnames):
            raise ValueError("constraint names must be unique")
        known = set(names)
        for where, terms in [
            ("objective", self.objective.terms),
            *((f"constraint {c.name}", c.terms) for c in self.constraints),
        ]:
            unknown = sorted(set(terms) - known)
            if unknown:
                raise ValueError(f"{where} refers to unknown variables {unknown[:5]}")
        return self


class SolveOptions(_Strict):
    time_limit_s: float = Field(30.0, gt=0, le=600)
    mip_rel_gap: float = Field(
        1e-4, ge=0, le=0.5, description="Stop when the relative gap is below this"
    )
    feasibility_tol: float = Field(
        1e-6, gt=0, le=1e-3, description="Tolerance of Axiom's own check"
    )


SolveStatus = Literal["optimal", "feasible", "infeasible", "unbounded", "time_limit", "error"]


class ConstraintReport(_Strict):
    name: str
    op: str
    lhs: float
    rhs: float
    slack: float = Field(description="rhs − lhs for ≤, lhs − rhs for ≥, |lhs − rhs| for ==")
    binding: bool
    violation: float
    shadow_price: float | None = Field(
        None, description="LP only: objective change per unit increase of rhs"
    )
    unit: str


class VariableReport(_Strict):
    name: str
    value: float
    unit: str
    kind: str
    description: str = ""
    lower: float | None
    upper: float | None
    reduced_cost: float | None = None
    objective_contribution: float


class SolveResult(_Strict):
    status: SolveStatus
    recommendation_allowed: bool
    message: str
    objective_value: float | None = None
    best_bound: float | None = None
    gap: float | None = Field(None, description="Relative gap between incumbent and bound (MILP)")
    variables: list[VariableReport] = Field(default_factory=list)
    constraints: list[ConstraintReport] = Field(default_factory=list)
    max_violation: float | None = None
    integrality_violation: float | None = None
    problem_class: Literal["LP", "MILP"]
    solver: str
    runtime_s: float
    nodes: int | None = None
    notes: list[str] = Field(default_factory=list)


# --- sweeps and scenarios -------------------------------------------------------------
class Change(_Strict):
    """Overrides a single number of the model (deterministic scenario / sweep axis)."""

    target: Literal["rhs", "objective_coef", "constraint_coef", "variable_upper", "variable_lower"]
    constraint: str | None = None
    variable: str | None = None
    value: float

    @model_validator(mode="after")
    def _needs(self) -> Change:
        if self.target in {"rhs", "constraint_coef"} and not self.constraint:
            raise ValueError(f"{self.target} needs a constraint")
        if self.target != "rhs" and not self.variable:
            raise ValueError(f"{self.target} needs a variable")
        return self


class Scenario(_Strict):
    name: str = Field(min_length=1, max_length=120)
    changes: list[Change] = Field(default_factory=list, max_length=200)
    note: str = Field("", max_length=1000)


class SweepRequest(_Strict):
    axis: Change = Field(description="value is ignored; values gives the points")
    values: list[float] = Field(min_length=2, max_length=50)


# --- uncertainty ----------------------------------------------------------------------
class Distribution(_Strict):
    kind: Literal["normal", "lognormal", "uniform", "triangular", "fixed"]
    mean: float | None = None
    sd: float | None = Field(None, ge=0)
    low: float | None = None
    mode: float | None = None
    high: float | None = None
    value: float | None = None
    mu_log: float | None = Field(None, description="lognormal: mean of log(X)")
    sigma_log: float | None = Field(None, ge=0, description="lognormal: SD of log(X)")

    @model_validator(mode="after")
    def _params(self) -> Distribution:
        need = {
            "normal": ("mean", "sd"),
            "lognormal": ("mu_log", "sigma_log"),
            "uniform": ("low", "high"),
            "triangular": ("low", "mode", "high"),
            "fixed": ("value",),
        }[self.kind]
        missing = [k for k in need if getattr(self, k) is None]
        if missing:
            raise ValueError(f"{self.kind} distribution needs {missing}")
        if self.kind == "uniform" and not (
            self.low is not None and self.high is not None and self.low < self.high
        ):
            raise ValueError("uniform needs low < high")
        if self.kind == "triangular" and not (
            self.low is not None
            and self.mode is not None
            and self.high is not None
            and self.low <= self.mode <= self.high
            and self.low < self.high
        ):
            raise ValueError("triangular needs low ≤ mode ≤ high and low < high")
        return self


class UncertainInput(_Strict):
    name: str = Field(pattern=NAME)
    target: Change = Field(description="Which number is uncertain (value ignored)")
    distribution: Distribution
    evidence: list[EvidenceRef] = Field(default_factory=list, max_length=10)


class MonteCarloRequest(_Strict):
    inputs: list[UncertainInput] = Field(min_length=1, max_length=50)
    correlation: list[list[float]] | None = Field(
        None,
        description="Spearman-like rank correlations via a Gaussian copula; matrix in input order",
    )
    mode: Literal["evaluate", "reoptimize"] = Field(
        "evaluate",
        description="evaluate: fixed decision under uncertain numbers; reoptimize: solve per sample",
    )
    samples: int = Field(10_000, ge=100, le=200_000)
    seed: int = Field(42, ge=0, le=2**32 - 1)

    @model_validator(mode="after")
    def _limits(self) -> MonteCarloRequest:
        if self.mode == "reoptimize" and self.samples > 1_000:
            raise ValueError("reoptimize is limited to 1,000 samples (one solve per sample)")
        names = [i.name for i in self.inputs]
        if len(set(names)) != len(names):
            raise ValueError("uncertain input names must be unique")
        if self.correlation is not None and (
            len(self.correlation) != len(self.inputs)
            or any(len(r) != len(self.inputs) for r in self.correlation)
        ):
            raise ValueError("correlation must be a square matrix with one row per input")
        return self


class Summary(_Strict):
    mean: float | None
    sd: float | None
    mc_se_mean: float | None = Field(description="Monte Carlo standard error of the mean")
    p05: float | None
    p50: float | None
    p95: float | None
    minimum: float | None
    maximum: float | None
    n: int


class MonteCarloResult(_Strict):
    mode: str
    seed: int
    samples: int
    objective: Summary
    constraint_violation: list[dict[str, JsonValue]] = Field(
        default_factory=list,
        description="Probability each constraint is violated (evaluate) / status counts (reoptimize)",
    )
    sensitivity: list[dict[str, JsonValue]] = Field(
        default_factory=list, description="Rank correlation of each input with the objective"
    )
    histogram: dict[str, list[float]] = Field(default_factory=dict)
    statuses: dict[str, int] = Field(default_factory=dict)
    notes: list[str] = Field(default_factory=list)


# --- runs --------------------------------------------------------------------------------
RunKind = Literal["solve", "sweep", "scenarios", "monte_carlo"]


class DecisionRunConfig(_Strict):
    kind: RunKind
    options: SolveOptions = Field(default_factory=SolveOptions)
    sweep: SweepRequest | None = None
    scenarios: list[Scenario] | None = Field(None, max_length=20)
    monte_carlo: MonteCarloRequest | None = None

    @model_validator(mode="after")
    def _payload(self) -> DecisionRunConfig:
        need = {"sweep": self.sweep, "scenarios": self.scenarios, "monte_carlo": self.monte_carlo}
        if self.kind in need and need[self.kind] is None:
            raise ValueError(f"a {self.kind} run needs its '{self.kind}' settings")
        if (
            self.kind == "scenarios"
            and self.scenarios is not None
            and len({s.name for s in self.scenarios}) != len(self.scenarios)
        ):
            raise ValueError("scenario names must be unique")
        return self


class ModelRevisionRef(_Strict):
    model_id: str | None
    revision: int | None
    sha256: str


class DecisionRunEnvelope(_Strict):
    """Everything needed to trace a result: the exact model revision (hash), settings,
    solver, environment and seed. Results are stored once and never modified."""

    schema_version: int = 1
    kind: RunKind
    model: ModelRevisionRef
    config: DecisionRunConfig
    status: str
    solve: SolveResult | None = None
    sweep: list[dict[str, JsonValue]] | None = None
    scenarios: list[dict[str, JsonValue]] | None = None
    monte_carlo: MonteCarloResult | None = None
    environment: dict[str, str]
    environment_hash: str
    run_id: str | None = None
    duration_ms: int
