"""Model templates (P6.1): structured inputs → an explicit ``OptimizationModel``.

Templates only *write the model*; the result is an ordinary model that the user can inspect,
edit and solve. Names are sanitised into identifiers and keep a readable description.

* resource_allocation – choose quantities of activities to maximise value within resource
  capacities (a budget is a resource): max Σ v_i x_i  s.t. Σ u_ri x_i ≤ cap_r, min_i ≤ x_i ≤ max_i.
* transportation – ship from origins to destinations at minimum cost:
  min Σ c_od x_od  s.t. Σ_d x_od ≤ supply_o, Σ_o x_od ≥ demand_d (or = when balanced is chosen).
* scheduling – assign workers to shifts (binary) at minimum cost: coverage per shift ≥
  requirement, shifts per worker ≤ max, unavailable pairs fixed to 0.
"""

from __future__ import annotations

import re
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, TypeAdapter, model_validator

from axiom_engine.contracts.optimization import EvidenceRef, OptimizationModel
from axiom_engine.errors import EngineError


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


def ident(label: str, taken: set[str], prefix: str) -> str:
    base = re.sub(r"[^A-Za-z0-9_]+", "_", label).strip("_")[:40] or prefix
    if not re.match(r"[A-Za-z_]", base):
        base = f"{prefix}_{base}"
    name, i = base, 2
    while name in taken:
        name, i = f"{base}_{i}", i + 1
    taken.add(name)
    return name


class Activity(_Strict):
    name: str = Field(min_length=1, max_length=80)
    value: float = Field(description="Objective value per unit")
    usage: dict[str, float] = Field(
        default_factory=dict, description="resource name → use per unit"
    )
    min_qty: float = Field(0.0, ge=0)
    max_qty: float | None = Field(None, ge=0)
    integer: bool = False


class Resource(_Strict):
    name: str = Field(min_length=1, max_length=80)
    capacity: float
    unit: str = Field("", max_length=40)
    evidence: list[EvidenceRef] = Field(default_factory=list, max_length=10)


class ResourceAllocation(_Strict):
    template: Literal["resource_allocation"]
    name: str = Field("Resource allocation", max_length=120)
    value_unit: str = Field("", max_length=40)
    quantity_unit: str = Field("units", max_length=40)
    activities: list[Activity] = Field(min_length=1, max_length=500)
    resources: list[Resource] = Field(min_length=1, max_length=200)

    @model_validator(mode="after")
    def _known(self) -> ResourceAllocation:
        known = {r.name for r in self.resources}
        for a in self.activities:
            unknown = set(a.usage) - known
            if unknown:
                raise ValueError(f"activity '{a.name}' uses unknown resources {sorted(unknown)}")
        return self


class Transportation(_Strict):
    template: Literal["transportation"]
    name: str = Field("Transportation", max_length=120)
    quantity_unit: str = Field("units", max_length=40)
    cost_unit: str = Field("", max_length=40)
    supply: dict[str, float] = Field(min_length=1, max_length=100)
    demand: dict[str, float] = Field(min_length=1, max_length=100)
    cost: dict[str, dict[str, float]] = Field(
        description="origin → destination → cost per unit; missing pair = no route"
    )
    meet_demand_exactly: bool = False
    integer: bool = False


class Scheduling(_Strict):
    template: Literal["scheduling"]
    name: str = Field("Shift scheduling", max_length=120)
    cost_unit: str = Field("", max_length=40)
    workers: dict[str, float] = Field(
        min_length=1, max_length=200, description="worker → cost per shift"
    )
    shifts: dict[str, int] = Field(
        min_length=1, max_length=200, description="shift → workers required"
    )
    max_shifts_per_worker: int = Field(5, ge=1, le=100)
    unavailable: list[tuple[str, str]] = Field(
        default_factory=list, max_length=20_000, description="(worker, shift) pairs"
    )


TemplateInput = Annotated[
    ResourceAllocation | Transportation | Scheduling, Field(discriminator="template")
]
_ADAPTER: TypeAdapter[ResourceAllocation | Transportation | Scheduling] = TypeAdapter(TemplateInput)


def build(raw: dict[str, object]) -> OptimizationModel:
    try:
        spec = _ADAPTER.validate_python(raw)
    except ValueError as exc:
        raise EngineError("invalid_template", f"Invalid template input: {exc}") from exc
    if isinstance(spec, ResourceAllocation):
        return _allocation(spec)
    if isinstance(spec, Transportation):
        return _transport(spec)
    return _schedule(spec)


def _allocation(s: ResourceAllocation) -> OptimizationModel:
    taken: set[str] = set()
    var = {a.name: ident(a.name, taken, "x") for a in s.activities}
    if len(var) != len(s.activities):
        raise EngineError("invalid_template", "Activity names must be unique.")
    ctaken: set[str] = set()
    return OptimizationModel(
        name=s.name,
        description="Maximise total value of activities within resource capacities.",
        objective={
            "sense": "max",
            "terms": {var[a.name]: a.value for a in s.activities},
            "unit": s.value_unit,
            "description": "Total value",
        },
        variables=[
            {
                "name": var[a.name],
                "kind": "integer" if a.integer else "continuous",
                "lower": a.min_qty,
                "upper": a.max_qty,
                "unit": s.quantity_unit,
                "description": a.name,
            }
            for a in s.activities
        ],
        constraints=[
            {
                "name": ident(f"cap_{r.name}", ctaken, "cap"),
                "terms": {
                    var[a.name]: a.usage[r.name] for a in s.activities if a.usage.get(r.name)
                },
                "op": "<=",
                "rhs": r.capacity,
                "unit": r.unit,
                "description": f"Capacity of {r.name}",
                "evidence": r.evidence,
            }
            for r in s.resources
        ],
        assumptions=[
            "Value and resource use are proportional to quantity (linear), with no economies of scale.",
            "Activities do not interact except through shared resources.",
        ],
    )


def _transport(s: Transportation) -> OptimizationModel:
    taken: set[str] = set()
    variables, var = [], {}
    for o, row in s.cost.items():
        if o not in s.supply:
            raise EngineError("invalid_template", f"Cost given for unknown origin '{o}'.")
        for d in row:
            if d not in s.demand:
                raise EngineError("invalid_template", f"Cost given for unknown destination '{d}'.")
            var[(o, d)] = ident(f"ship_{o}_to_{d}", taken, "ship")
            variables.append(
                {
                    "name": var[(o, d)],
                    "kind": "integer" if s.integer else "continuous",
                    "lower": 0.0,
                    "unit": s.quantity_unit,
                    "description": f"{o} → {d}",
                }
            )
    if not variables:
        raise EngineError(
            "invalid_template", "No routes: give at least one origin → destination cost."
        )
    ctaken: set[str] = set()
    cons = [
        {
            "name": ident(f"supply_{o}", ctaken, "supply"),
            "terms": {var[k]: 1.0 for k in var if k[0] == o},
            "op": "<=",
            "rhs": cap,
            "unit": s.quantity_unit,
            "description": f"Supply at {o}",
        }
        for o, cap in s.supply.items()
        if any(k[0] == o for k in var)
    ]
    for d, need in s.demand.items():
        terms = {var[k]: 1.0 for k in var if k[1] == d}
        if not terms:
            raise EngineError(
                "invalid_template", f"Destination '{d}' has no route; its demand cannot be met."
            )
        cons.append(
            {
                "name": ident(f"demand_{d}", ctaken, "demand"),
                "terms": terms,
                "op": "==" if s.meet_demand_exactly else ">=",
                "rhs": need,
                "unit": s.quantity_unit,
                "description": f"Demand at {d}",
            }
        )
    return OptimizationModel(
        name=s.name,
        description="Minimise total shipping cost subject to supply and demand.",
        objective={
            "sense": "min",
            "terms": {var[(o, d)]: s.cost[o][d] for (o, d) in var},
            "unit": s.cost_unit,
            "description": "Total shipping cost",
        },
        variables=variables,
        constraints=cons,
        assumptions=[
            "Cost per unit is constant on each route (no fixed charges or volume discounts).",
            "Missing routes are unavailable.",
        ],
    )


def _schedule(s: Scheduling) -> OptimizationModel:
    unknown = [(w, sh) for w, sh in s.unavailable if w not in s.workers or sh not in s.shifts]
    if unknown:
        raise EngineError(
            "invalid_template",
            f"Unavailable pairs refer to unknown workers or shifts: {unknown[:3]}.",
        )
    blocked = set(s.unavailable)
    taken: set[str] = set()
    var = {(w, sh): ident(f"{w}_on_{sh}", taken, "a") for w in s.workers for sh in s.shifts}
    ctaken: set[str] = set()
    cons = [
        {
            "name": ident(f"cover_{sh}", ctaken, "cover"),
            "terms": {var[(w, sh)]: 1.0 for w in s.workers},
            "op": ">=",
            "rhs": float(need),
            "unit": "workers",
            "description": f"Coverage of {sh}",
        }
        for sh, need in s.shifts.items()
    ]
    cons += [
        {
            "name": ident(f"max_{w}", ctaken, "max"),
            "terms": {var[(w, sh)]: 1.0 for sh in s.shifts},
            "op": "<=",
            "rhs": float(s.max_shifts_per_worker),
            "unit": "shifts",
            "description": f"Shifts of {w}",
        }
        for w in s.workers
    ]
    return OptimizationModel(
        name=s.name,
        description="Assign workers to shifts at minimum cost while covering every shift.",
        objective={
            "sense": "min",
            "terms": {var[k]: s.workers[k[0]] for k in var},
            "unit": s.cost_unit,
            "description": "Total staffing cost",
        },
        variables=[
            {
                "name": var[(w, sh)],
                "kind": "binary",
                "upper": 0.0 if (w, sh) in blocked else 1.0,
                "unit": "assignment",
                "description": f"{w} works {sh}",
            }
            for (w, sh) in var
        ],
        constraints=cons,
        assumptions=[
            "Each assignment costs the worker's rate per shift; there are no overtime rules beyond the shift maximum.",
            "Unavailable pairs are fixed to 0.",
        ],
    )
