"""Curated mechanistic (ODE / stock-flow) templates with explicit equations and units (P5B).

Equations are fixed Python code reviewed with the template — nothing is parsed or evaluated
from user input. Each template declares its states, parameters (with unit *dimensions* and
hard bounds), structural assumptions and an analytic solution where one exists.

Units: the user declares the model time unit (s, min, h, day, week) and the state unit (a
free label such as "units" or "%"). Parameter values are given with a unit string, checked
against the parameter's dimension and converted to the model time unit:
* ``rate``         1/<time>             e.g. "1/day"
* ``state``        <state unit>         e.g. "units"
* ``state_rate``   <state unit>/<time>  e.g. "units/day"
Anything else (wrong dimension, unknown time unit, other state unit) is refused.
"""

from __future__ import annotations

import math
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict

from axiom_engine.errors import EngineError

SECONDS = {"s": 1.0, "min": 60.0, "h": 3600.0, "day": 86400.0, "week": 604800.0}
TimeUnit = Literal["s", "min", "h", "day", "week"]
Dimension = Literal["rate", "state", "state_rate"]


@dataclass(frozen=True)
class ParamDef:
    name: str
    dimension: Dimension
    lower: float
    upper: float
    description: str


@dataclass(frozen=True)
class Template:
    id: str
    title: str
    description: str
    equations: tuple[str, ...]
    state: str
    params: tuple[ParamDef, ...]
    structural_assumptions: tuple[str, ...]
    needs_driver: bool = False  # exogenous series from data (e.g. demand)
    driver_name: str | None = None
    rhs: Callable[[float, Any, dict[str, float], Callable[[float], float] | None], Any] = field(
        repr=False, default=lambda t, y, p, d: y
    )
    analytic: Callable[[Any, float, dict[str, float]], Any] | None = field(repr=False, default=None)


def _decay_rhs(t: float, y: Any, p: dict[str, float], drv: Callable[[float], float] | None) -> Any:
    return [-p["k"] * (y[0] - p["x_inf"])]


def _decay_exact(t: Any, x0: float, p: dict[str, float]) -> Any:
    import numpy as np  # noqa: PLC0415

    return p["x_inf"] + (x0 - p["x_inf"]) * np.exp(-p["k"] * np.asarray(t, dtype=float))


def _inventory_rhs(
    t: float, y: Any, p: dict[str, float], drv: Callable[[float], float] | None
) -> Any:
    demand = drv(t) if drv is not None else 0.0
    return [p["production"] - demand - p["loss"] * y[0]]


TEMPLATES: dict[str, Template] = {
    t.id: t
    for t in (
        Template(
            id="first_order_decay",
            title="First-order decay / degradation",
            description="A quantity relaxes exponentially towards a floor (equipment condition, concentration, remaining value).",
            equations=(
                "dX/dt = −k · (X − X∞)",
                "X(0) = X₀",
                "Analytic: X(t) = X∞ + (X₀ − X∞) · e^(−k·t)",
            ),
            state="X",
            params=(
                ParamDef(
                    "k", "rate", 0.0, 1e6, "Decay rate constant (1/time); half-life = ln 2 / k"
                ),
                ParamDef("x_inf", "state", -1e12, 1e12, "Asymptotic floor X∞ (0 for pure decay)"),
            ),
            structural_assumptions=(
                "The rate of change is proportional to the distance from the floor (first-order kinetics).",
                "The rate constant k and the floor X∞ are constant over time.",
                "No external inputs or interventions during the observed period.",
            ),
            rhs=_decay_rhs,
            analytic=_decay_exact,
        ),
        Template(
            id="inventory_stock_flow",
            title="Inventory stock-flow",
            description="Stock accumulates constant production minus observed demand, with proportional loss (spoilage/shrinkage).",
            equations=(
                "dS/dt = p − D(t) − λ · S",
                "S(0) = S₀",
                "D(t): observed demand, linearly interpolated between observations",
            ),
            state="S",
            params=(
                ParamDef(
                    "production",
                    "state_rate",
                    0.0,
                    1e12,
                    "Constant production / replenishment rate p",
                ),
                ParamDef("loss", "rate", 0.0, 1e6, "Proportional loss rate λ"),
            ),
            structural_assumptions=(
                "Production is constant over the period; demand is fully served from stock (no backorders, stock may go negative only if the data do).",
                "Losses are proportional to the stock on hand.",
                "Demand between observations follows the straight line between observed values.",
            ),
            needs_driver=True,
            driver_name="demand",
            rhs=_inventory_rhs,
        ),
    )
}


class TemplateInfo(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: str
    title: str
    description: str
    equations: list[str]
    state: str
    parameters: list[dict[str, Any]]
    structural_assumptions: list[str]
    driver: str | None
    analytic_solution: bool


def template_infos() -> list[TemplateInfo]:
    return [
        TemplateInfo(
            id=t.id,
            title=t.title,
            description=t.description,
            equations=list(t.equations),
            state=t.state,
            parameters=[
                {
                    "name": p.name,
                    "dimension": p.dimension,
                    "lower": p.lower,
                    "upper": p.upper,
                    "description": p.description,
                }
                for p in t.params
            ],
            structural_assumptions=list(t.structural_assumptions),
            driver=t.driver_name,
            analytic_solution=t.analytic is not None,
        )
        for t in TEMPLATES.values()
    ]


def get_template(template_id: str) -> Template:
    try:
        return TEMPLATES[template_id]
    except KeyError:
        raise EngineError(
            "unknown_template", f"Unknown mechanistic template '{template_id[:64]}'."
        ) from None


def convert(
    value: float, unit: str, dimension: Dimension, *, time_unit: str, state_unit: str, name: str
) -> float:
    """Convert a parameter value to model units; refuse dimensionally wrong units."""
    u = unit.strip().replace(" ", "")
    model_s = SECONDS[time_unit]

    def bad(expected: str) -> EngineError:
        return EngineError(
            "unit_error",
            f"'{name}' has unit '{unit}', but its dimension is {expected}.",
            {"parameter": name, "unit": unit},
        )

    if dimension == "state":
        if u != state_unit.replace(" ", ""):
            raise bad(f"the state unit '{state_unit}'")
        return value
    num, sep, den = u.partition("/")
    if not sep or den not in SECONDS:
        raise bad("1/<time>" if dimension == "rate" else f"{state_unit}/<time>")
    expected_num = "1" if dimension == "rate" else state_unit.replace(" ", "")
    if num != expected_num:
        raise bad("1/<time>" if dimension == "rate" else f"{state_unit}/<time>")
    # value per `den` → per model time unit
    return value * model_s / SECONDS[den]


def check_bounds(name: str, value: float, lo: float, hi: float) -> None:
    if not math.isfinite(value) or value < lo or value > hi:
        raise EngineError(
            "parameter_out_of_bounds",
            f"'{name}' = {value} is outside its allowed range [{lo:g}, {hi:g}].",
            {"parameter": name},
        )
