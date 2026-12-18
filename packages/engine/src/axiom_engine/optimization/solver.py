"""LP/MILP solving with HiGHS (SciPy ``linprog`` / ``milp``), status mapping and an
independent feasibility check.

* Pure LPs use ``linprog(method="highs")`` so shadow prices and reduced costs are available;
  any integer/binary variable makes it a MILP (``milp``; duals are not reported because they
  are not meaningful for integer programs).
* Status mapping: optimal; ``feasible`` = time/iteration limit with an incumbent (objective,
  best bound and relative gap reported); ``time_limit`` = limit reached without an
  incumbent; infeasible; unbounded; error. HiGHS sometimes reports "infeasible or unbounded"
  (presolve); Axiom then solves the feasibility problem (zero objective) to tell them apart.
* Independent check: the returned vector (integer variables rounded when within 1e-6) is
  re-evaluated against every constraint, bound and integrality requirement with a scaled
  tolerance. A vector that fails is never recommended (status ``error``).
"""

from __future__ import annotations

import math
import time
from typing import Any

import numpy as np

from axiom_engine.contracts.optimization import (
    Change,
    ConstraintReport,
    OptimizationModel,
    SolveOptions,
    SolveResult,
    VariableReport,
)
from axiom_engine.environment import package_version
from axiom_engine.errors import EngineError

INT_SNAP = 1e-6


def _z(v: float) -> float:
    """Normalise IEEE negative zero (and tiny round-off) for reporting."""
    return 0.0 if abs(v) < 1e-12 else float(v)


class Compiled:
    """Matrix form: minimise c·x (sense handled by ``sign``) subject to lo ≤ A x ≤ hi."""

    def __init__(self, model: OptimizationModel) -> None:
        from scipy.sparse import csr_matrix  # noqa: PLC0415

        self.model = model
        self.names = [v.name for v in model.variables]
        self.index = {n: i for i, n in enumerate(self.names)}
        n = len(self.names)
        self.sign = -1.0 if model.objective.sense == "max" else 1.0
        self.c = np.zeros(n)
        for name, coef in model.objective.terms.items():
            self.c[self.index[name]] += coef
        self.lb = np.array(
            [-np.inf if v.lower is None else v.lower for v in model.variables], dtype=float
        )
        self.ub = np.array(
            [np.inf if v.upper is None else v.upper for v in model.variables], dtype=float
        )
        self.integer = np.array([v.kind != "continuous" for v in model.variables])
        rows, cols, vals = [], [], []
        for r, con in enumerate(model.constraints):
            for name, coef in con.terms.items():
                rows.append(r)
                cols.append(self.index[name])
                vals.append(coef)
        self.A = csr_matrix((vals, (rows, cols)), shape=(len(model.constraints), n))
        self.rhs = np.array([c.rhs for c in model.constraints], dtype=float)
        self.ops = [c.op for c in model.constraints]

    @property
    def is_mip(self) -> bool:
        return bool(self.integer.any())


def apply_changes(model: OptimizationModel, changes: list[Change]) -> OptimizationModel:
    """A new model with the given numbers overridden (the input model is not modified)."""
    data = model.model_dump(mode="python")
    cons = {c["name"]: c for c in data["constraints"]}
    vars_ = {v["name"]: v for v in data["variables"]}
    for ch in changes:
        if ch.constraint is not None and ch.constraint not in cons:
            raise EngineError("unknown_constraint", f"No constraint named '{ch.constraint}'.")
        if ch.variable is not None and ch.variable not in vars_:
            raise EngineError("unknown_variable", f"No variable named '{ch.variable}'.")
        if ch.target == "rhs":
            cons[ch.constraint]["rhs"] = ch.value
        elif ch.target == "objective_coef":
            data["objective"]["terms"][ch.variable] = ch.value
        elif ch.target == "constraint_coef":
            cons[ch.constraint]["terms"][ch.variable] = ch.value
        elif ch.target == "variable_upper":
            vars_[ch.variable]["upper"] = ch.value
        else:
            vars_[ch.variable]["lower"] = ch.value
    try:
        return OptimizationModel.model_validate(data)
    except ValueError as exc:
        raise EngineError("invalid_change", f"The change makes the model invalid: {exc}") from exc


def _feasibility(m: Compiled, options: SolveOptions) -> str:
    """'feasible' / 'infeasible' / 'unknown' for the constraint set alone."""
    from scipy.optimize import Bounds, LinearConstraint, milp  # noqa: PLC0415

    lo, hi = _row_bounds(m)
    cons = [LinearConstraint(m.A, lo, hi)] if m.A.shape[0] else []
    r = milp(
        np.zeros(len(m.names)),
        integrality=m.integer.astype(int),
        bounds=Bounds(m.lb, m.ub),
        constraints=cons,
        options={"time_limit": options.time_limit_s, "disp": False},
    )
    return {0: "feasible", 2: "infeasible"}.get(int(r.status), "unknown")


def _row_bounds(m: Compiled) -> tuple[Any, Any]:
    lo = np.array([(-np.inf if op == "<=" else r) for op, r in zip(m.ops, m.rhs, strict=True)])
    hi = np.array([(np.inf if op == ">=" else r) for op, r in zip(m.ops, m.rhs, strict=True)])
    return lo, hi


def check(m: Compiled, x: Any, tol: float) -> tuple[float, float, Any]:
    """(max scaled constraint/bound violation, max integrality violation, A x)."""
    ax = m.A @ x if m.A.shape[0] else np.zeros(0)
    viol = 0.0
    for lhs, op, rhs in zip(ax, m.ops, m.rhs, strict=True):
        scale = 1.0 + abs(rhs)
        v = (
            max(lhs - rhs, 0.0)
            if op == "<="
            else max(rhs - lhs, 0.0)
            if op == ">="
            else abs(lhs - rhs)
        )
        viol = max(viol, v / scale)
    lowv = np.where(
        np.isfinite(m.lb),
        np.maximum(m.lb - x, 0) / (1 + np.abs(np.nan_to_num(m.lb, posinf=0, neginf=0))),
        0,
    )
    upv = np.where(
        np.isfinite(m.ub),
        np.maximum(x - m.ub, 0) / (1 + np.abs(np.nan_to_num(m.ub, posinf=0, neginf=0))),
        0,
    )
    viol = max(viol, float(np.max(lowv, initial=0.0)), float(np.max(upv, initial=0.0)))
    intv = (
        float(np.max(np.abs(x[m.integer] - np.round(x[m.integer])), initial=0.0))
        if m.integer.any()
        else 0.0
    )
    return viol, intv, ax


def solve(model: OptimizationModel, options: SolveOptions | None = None) -> SolveResult:
    from scipy.optimize import Bounds, LinearConstraint, linprog, milp  # noqa: PLC0415

    options = options or SolveOptions()
    m = Compiled(model)
    started = time.perf_counter()
    solver = f"HiGHS via SciPy {package_version('scipy')}"
    duals: Any = None
    reduced: Any = None
    nodes = None
    bound = None
    gap = None
    notes: list[str] = []
    cls = "MILP" if m.is_mip else "LP"
    if m.is_mip:
        lo, hi = _row_bounds(m)
        cons = [LinearConstraint(m.A, lo, hi)] if m.A.shape[0] else []
        r = milp(
            m.sign * m.c,
            integrality=m.integer.astype(int),
            bounds=Bounds(m.lb, m.ub),
            constraints=cons,
            options={
                "time_limit": options.time_limit_s,
                "mip_rel_gap": options.mip_rel_gap,
                "disp": False,
            },
        )
        nodes = int(r.mip_node_count) if getattr(r, "mip_node_count", None) is not None else None
        if getattr(r, "mip_dual_bound", None) is not None and math.isfinite(r.mip_dual_bound):
            bound = m.sign * float(r.mip_dual_bound) + model.objective.constant
        gap = (
            float(r.mip_gap)
            if getattr(r, "mip_gap", None) is not None and math.isfinite(r.mip_gap)
            else None
        )
        code, x, msg = int(r.status), r.x, str(r.message)
    else:
        le = [i for i, op in enumerate(m.ops) if op != "=="]
        eq = [i for i, op in enumerate(m.ops) if op == "=="]
        flip = np.array([1.0 if m.ops[i] == "<=" else -1.0 for i in le])
        A_ub = m.A[le].multiply(flip[:, None]).tocsr() if le else None
        b_ub = m.rhs[le] * flip if le else None
        r = linprog(
            m.sign * m.c,
            A_ub=A_ub,
            b_ub=b_ub,
            A_eq=m.A[eq] if eq else None,
            b_eq=m.rhs[eq] if eq else None,
            bounds=list(zip(m.lb, m.ub, strict=True)),
            method="highs",
            options={"time_limit": options.time_limit_s},
        )
        code, x, msg = int(r.status), r.x, str(r.message)
        if code == 0:
            duals = np.zeros(len(m.ops))
            if le:
                duals[le] = m.sign * r.ineqlin.marginals * flip
            if eq:
                duals[eq] = m.sign * r.eqlin.marginals
            reduced = m.sign * (r.lower.marginals + r.upper.marginals)
    runtime = time.perf_counter() - started
    ambiguous = "infeasible or unbounded" in msg.lower() or "unbounded or infeasible" in msg.lower()
    if code == 0:
        status = "optimal"
    elif code == 2 and not ambiguous:
        status = "infeasible"
    elif code == 3 and not ambiguous:
        status = "unbounded"
    elif ambiguous:
        kind = _feasibility(m, options)
        status = {"infeasible": "infeasible", "feasible": "unbounded"}.get(kind, "error")
        notes.append(
            f"The solver reported 'infeasible or unbounded'; a separate feasibility solve found the constraints {kind}."
        )
        x = None
    elif code == 1:
        status = "feasible" if x is not None else "time_limit"
        notes.append(
            "The time or iteration limit was reached"
            + (
                ": the incumbent is the best solution found, not proven optimal."
                if x is not None
                else " before any feasible solution was found."
            )
        )
    else:
        status = "error"
    if status not in {"optimal", "feasible"}:
        x = None
    result = SolveResult(
        status=status,
        recommendation_allowed=False,
        message=msg,
        problem_class=cls,
        solver=solver,
        runtime_s=round(runtime, 4),
        nodes=nodes,
        notes=notes,
        best_bound=bound if status == "feasible" else None,
        gap=gap if status == "feasible" else None,
    )
    if x is None:
        return result
    x = np.asarray(x, dtype=float).copy()
    snap = m.integer & (np.abs(x - np.round(x)) <= INT_SNAP)
    x[snap] = np.round(x[snap])
    viol, intv, ax = check(m, x, options.feasibility_tol)
    obj = float(m.c @ x) + model.objective.constant
    result.max_violation, result.integrality_violation = viol, intv
    result.objective_value = obj
    if status == "optimal" and m.is_mip:
        result.best_bound = bound
        result.gap = gap
    if viol > options.feasibility_tol or intv > options.feasibility_tol:
        result.status = "error"
        result.objective_value = None
        result.notes.append(
            f"The solver's vector failed Axiom's independent check (max violation {viol:.3g}, integrality {intv:.3g}); it is not returned as a recommendation."
        )
        return result
    result.recommendation_allowed = True
    result.variables = [
        VariableReport(
            name=v.name,
            value=_z(x[i]),
            unit=v.unit,
            kind=v.kind,
            description=v.description,
            lower=v.lower,
            upper=v.upper,
            reduced_cost=None if reduced is None else _z(reduced[i]),
            objective_contribution=_z(m.c[i] * x[i]),
        )
        for i, v in enumerate(model.variables)
    ]
    reports = []
    for i, con in enumerate(model.constraints):
        lhs = float(ax[i])
        slack = (
            con.rhs - lhs
            if con.op == "<="
            else lhs - con.rhs
            if con.op == ">="
            else -abs(lhs - con.rhs)
        )
        tol = options.feasibility_tol * (1 + abs(con.rhs))
        reports.append(
            ConstraintReport(
                name=con.name,
                op=con.op,
                lhs=lhs,
                rhs=con.rhs,
                slack=abs(slack) if con.op == "==" else slack,
                binding=abs(slack) <= max(tol, 1e-9),
                violation=max(-slack, 0.0) if con.op != "==" else abs(lhs - con.rhs),
                shadow_price=None if duals is None else _z(duals[i]),
                unit=con.unit,
            )
        )
    result.constraints = reports
    if duals is not None:
        result.notes.append(
            "Shadow prices: change in the optimal objective per unit increase of a constraint's right-hand side, valid only within the current basis (small changes)."
        )
    elif m.is_mip:
        result.notes.append(
            "Shadow prices are not reported for integer programs; use a sweep to see how the optimum responds to a right-hand side."
        )
    return result


def sweep(
    model: OptimizationModel, axis: Change, values: list[float], options: SolveOptions
) -> list[dict[str, Any]]:
    """Re-solve the model for each value of one number (e.g. a budget)."""
    out = []
    for v in values:
        r = solve(apply_changes(model, [axis.model_copy(update={"value": v})]), options)
        out.append(
            {
                "value": v,
                "status": r.status,
                "objective": r.objective_value if r.recommendation_allowed else None,
                "gap": r.gap,
                "decision": {x.name: x.value for x in r.variables}
                if r.recommendation_allowed
                else None,
            }
        )
    return out
