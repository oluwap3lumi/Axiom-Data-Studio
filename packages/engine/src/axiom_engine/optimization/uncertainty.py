"""Monte Carlo analysis of an optimisation model (P6.2).

Inputs are explicit: each uncertain number (an objective coefficient, a constraint
coefficient, a right-hand side or a bound) gets a stated distribution. Dependence is
optional and explicit: a correlation matrix applied through a Gaussian copula (it is the
correlation of the underlying normal scores; for normal inputs it equals Pearson's
correlation, otherwise the achieved rank correlations are reported). Draws use NumPy's PCG64
with the recorded seed, so a run is reproducible in the same environment.

Modes:
* ``evaluate`` – the decision is fixed (the model's optimal solution under the stated base
  values) and its objective and constraint satisfaction are evaluated for every draw:
  distribution of the outcome and the probability each constraint is violated (Wilson
  interval). Vectorised; no re-solving.
* ``reoptimize`` – the model is re-solved for every draw (≤ 1,000): distribution of the
  optimal value and how often the problem became infeasible — the value of flexibility, not
  of one committed decision.
Results describe the consequences of the stated assumptions; they are not forecasts or
guarantees.
"""

from __future__ import annotations

import math
from typing import Any

import numpy as np

from axiom_engine.contracts.optimization import (
    Change,
    MonteCarloRequest,
    MonteCarloResult,
    OptimizationModel,
    SolveOptions,
    Summary,
    UncertainInput,
)
from axiom_engine.errors import EngineError
from axiom_engine.execution.context import ExecutionContext
from axiom_engine.optimization.solver import Compiled, apply_changes, check, solve


def _wilson(k: int, n: int, z: float = 1.959963984540054) -> tuple[float, float]:
    if k == 0:  # exact ends: avoid round-off such as 1e-19
        return 0.0, z * z / (n + z * z)
    if k == n:
        return max(0.0, n / (n + z * z)), 1.0
    p = k / n
    den = 1 + z * z / n
    centre = (p + z * z / (2 * n)) / den
    half = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n)) / den
    return max(0.0, centre - half), min(1.0, centre + half)


def draw(
    inputs: list[UncertainInput], correlation: list[list[float]] | None, n: int, seed: int
) -> Any:
    """(n × k) samples, column j for input j."""
    from scipy.stats import norm, triang  # noqa: PLC0415

    rng = np.random.Generator(np.random.PCG64(seed))
    k = len(inputs)
    z = rng.standard_normal((n, k))
    if correlation is not None:
        r = np.asarray(correlation, dtype=float)
        if (
            not np.allclose(r, r.T, atol=1e-12)
            or not np.allclose(np.diag(r), 1.0)
            or np.any(np.abs(r) > 1)
        ):
            raise EngineError(
                "invalid_correlation",
                "The correlation matrix must be symmetric with a unit diagonal and entries in [−1, 1].",
            )
        try:
            chol = np.linalg.cholesky(r)
        except np.linalg.LinAlgError as exc:
            raise EngineError(
                "invalid_correlation",
                "The correlation matrix is not positive definite (the stated correlations are mutually inconsistent).",
            ) from exc
        z = z @ chol.T
    out = np.empty((n, k))
    for j, inp in enumerate(inputs):
        d = inp.distribution
        zj = z[:, j]
        if d.kind == "normal":
            out[:, j] = d.mean + d.sd * zj  # type: ignore[operator]
        elif d.kind == "lognormal":
            out[:, j] = np.exp(d.mu_log + d.sigma_log * zj)  # type: ignore[operator]
        elif d.kind == "uniform":
            out[:, j] = d.low + (d.high - d.low) * norm.cdf(zj)  # type: ignore[operator]
        elif d.kind == "triangular":
            lo, hi, mo = (
                float(d.low or 0.0),
                float(d.high or 0.0),
                float(d.mode or 0.0),
            )  # validated non-null
            out[:, j] = triang.ppf(norm.cdf(zj), (mo - lo) / (hi - lo), loc=lo, scale=hi - lo)
        else:
            out[:, j] = d.value
    return out


def _summary(v: Any) -> Summary:
    v = v[np.isfinite(v)]
    if not len(v):
        return Summary(
            mean=None,
            sd=None,
            mc_se_mean=None,
            p05=None,
            p50=None,
            p95=None,
            minimum=None,
            maximum=None,
            n=0,
        )
    sd = float(v.std(ddof=1)) if len(v) > 1 else None
    q = np.percentile(v, [5, 50, 95])
    return Summary(
        mean=float(v.mean()),
        sd=sd,
        mc_se_mean=None if sd is None else sd / math.sqrt(len(v)),
        p05=float(q[0]),
        p50=float(q[1]),
        p95=float(q[2]),
        minimum=float(v.min()),
        maximum=float(v.max()),
        n=len(v),
    )


def _spearman(x: Any, y: Any) -> float | None:
    from scipy.stats import spearmanr  # noqa: PLC0415

    if np.ptp(x) == 0 or np.ptp(y) == 0:
        return None
    return float(spearmanr(x, y).statistic)


def _target_check(model: OptimizationModel, t: Change) -> None:
    apply_changes(
        model, [t.model_copy(update={"value": 0.0 if t.target != "variable_upper" else 1.0})]
    )


def run(
    model: OptimizationModel,
    req: MonteCarloRequest,
    options: SolveOptions,
    ctx: ExecutionContext | None = None,
) -> MonteCarloResult:
    for inp in req.inputs:
        _target_check(model, inp.target)
    seen = [(i.target.target, i.target.constraint, i.target.variable) for i in req.inputs]
    if len(set(seen)) != len(seen):
        raise EngineError("invalid_config", "Two uncertain inputs target the same number.")
    samples = draw(req.inputs, req.correlation, req.samples, req.seed)
    notes = [f"Draws: NumPy PCG64, seed {req.seed}, {req.samples:,} samples."]
    if req.correlation is not None:
        notes.append("Dependence: Gaussian copula with the stated correlation of normal scores.")
    sens: list[dict[str, Any]] = []
    if req.mode == "evaluate":
        base = solve(model, options)
        if not base.recommendation_allowed:
            raise EngineError(
                "no_base_decision",
                f"The base model has no feasible decision to evaluate (status: {base.status}).",
            )
        m = Compiled(model)
        x = np.array([v.value for v in base.variables])
        c = np.tile(m.c, (req.samples, 1))
        ax_base = m.A @ x if m.A.shape[0] else np.zeros(0)
        lhs = np.tile(ax_base, (req.samples, 1))
        rhs = np.tile(m.rhs, (req.samples, 1))
        lb = np.tile(m.lb, (req.samples, 1))
        ub = np.tile(m.ub, (req.samples, 1))
        row = {con.name: i for i, con in enumerate(model.constraints)}
        for j, inp in enumerate(req.inputs):
            t = inp.target
            col = samples[:, j]
            if t.target == "objective_coef":
                c[:, m.index[t.variable]] = col  # type: ignore[index]
            elif t.target == "rhs":
                rhs[:, row[t.constraint]] = col  # type: ignore[index]
            elif t.target == "constraint_coef":
                i, v = row[t.constraint], m.index[t.variable]  # type: ignore[index]
                base_coef = model.constraints[i].terms.get(t.variable, 0.0)  # type: ignore[arg-type]
                lhs[:, i] += (col - base_coef) * x[v]
            elif t.target == "variable_upper":
                ub[:, m.index[t.variable]] = col  # type: ignore[index]
            else:
                lb[:, m.index[t.variable]] = col  # type: ignore[index]
        obj = c @ x + model.objective.constant
        viol_rows = []
        tol = options.feasibility_tol
        for i, con in enumerate(model.constraints):
            scale = 1 + np.abs(rhs[:, i])
            bad = (
                (lhs[:, i] - rhs[:, i] > tol * scale)
                if con.op == "<="
                else (rhs[:, i] - lhs[:, i] > tol * scale)
                if con.op == ">="
                else (np.abs(lhs[:, i] - rhs[:, i]) > tol * scale)
            )
            k = int(bad.sum())
            lo, hi = _wilson(k, req.samples)
            viol_rows.append(
                {
                    "constraint": con.name,
                    "violated": k,
                    "probability": k / req.samples,
                    "ci_low": lo,
                    "ci_high": hi,
                }
            )
        bound_bad = int(
            np.any(
                (x < lb - tol * (1 + np.abs(lb))) | (x > ub + tol * (1 + np.abs(ub))), axis=1
            ).sum()
        )
        if any(i.target.target in {"variable_upper", "variable_lower"} for i in req.inputs):
            lo, hi = _wilson(bound_bad, req.samples)
            viol_rows.append(
                {
                    "constraint": "(variable bounds)",
                    "violated": bound_bad,
                    "probability": bound_bad / req.samples,
                    "ci_low": lo,
                    "ci_high": hi,
                }
            )
        for j, inp in enumerate(req.inputs):
            sens.append({"input": inp.name, "rank_correlation": _spearman(samples[:, j], obj)})
        notes.append(
            "Decision fixed at the base optimum: "
            + ", ".join(f"{v.name} = {v.value:.6g}" for v in base.variables[:20])
            + ("…" if len(base.variables) > 20 else "")
        )
        statuses: dict[str, int] = {}
        result_obj = obj
    else:
        vals = np.full(req.samples, np.nan)
        statuses = {}
        for s in range(req.samples):
            if ctx is not None:
                ctx.check_cancelled()
            changes = [
                inp.target.model_copy(update={"value": float(samples[s, j])})
                for j, inp in enumerate(req.inputs)
            ]
            try:
                r = solve(apply_changes(model, changes), options)
            except EngineError:
                statuses["invalid"] = statuses.get("invalid", 0) + 1
                continue
            statuses[r.status] = statuses.get(r.status, 0) + 1
            if r.recommendation_allowed and r.objective_value is not None:
                vals[s] = r.objective_value
        viol_rows = []
        ok = np.isfinite(vals)
        for j, inp in enumerate(req.inputs):
            sens.append(
                {
                    "input": inp.name,
                    "rank_correlation": _spearman(samples[ok, j], vals[ok])
                    if ok.sum() > 2
                    else None,
                }
            )
        notes.append(
            "Objective statistics cover draws with a feasible optimum only; the status counts show the rest."
        )
        result_obj = vals
    if req.correlation is not None and len(req.inputs) > 1:
        from scipy.stats import rankdata  # noqa: PLC0415

        rho = np.corrcoef(rankdata(samples, axis=0), rowvar=False)  # Spearman = Pearson of ranks
        notes.append(
            "Achieved rank correlations: "
            + "; ".join(
                f"{req.inputs[a].name}–{req.inputs[b].name} {rho[a, b]:.3f}"
                for a in range(len(req.inputs))
                for b in range(a + 1, len(req.inputs))
            )
        )
    fin = result_obj[np.isfinite(result_obj)]
    hist: dict[str, list[float]] = {}
    if len(fin) and np.ptp(fin) > 0:
        counts, edges = np.histogram(fin, bins=30)
        hist = {"counts": [float(v) for v in counts], "edges": [float(e) for e in edges]}
    return MonteCarloResult(
        mode=req.mode,
        seed=req.seed,
        samples=req.samples,
        objective=_summary(result_obj),
        constraint_violation=viol_rows,
        sensitivity=sens,
        histogram=hist,
        statuses=statuses,
        notes=notes,
    )


__all__ = ["check", "draw", "run"]
