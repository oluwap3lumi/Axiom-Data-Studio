"""Simulation and calibration of curated mechanistic templates (P5B).

* ``simulate`` (data-free, synchronous): integrates a template with SciPy ``solve_ivp``
  (declared method and tolerances); where an analytic solution exists it is evaluated too and
  the maximum numerical error is reported.
* ``mech.fit`` (registry method, runs in the job runner): calibrates the free parameters
  (and optionally the initial state) to observed data with bounded nonlinear least squares
  (SciPy ``least_squares``, trust-region reflective) on the training period, then evaluates
  the trajectory on a time-ordered holdout. Parameter SEs come from the Jacobian
  (s²·(JᵀJ)⁻¹, local, asymptotic); unidentifiable directions are reported, not hidden.
  Local normalised sensitivities and ±10 % one-at-a-time effects are reported.

Structural assumptions (the template's equations and any parameter the user fixes) are kept
separate from empirical estimates (fitted parameters with uncertainty).
"""

from __future__ import annotations

import math
from pathlib import Path
from typing import Any, Literal

import numpy as np
from pydantic import BaseModel, ConfigDict, Field, model_validator

from axiom_engine.contracts.envelope import Notice
from axiom_engine.contracts.schema import NUMERIC_TYPES, DatasetSchema, LogicalType
from axiom_engine.contracts.stats import (
    Assumption,
    AssumptionCheck,
    Estimate,
    Exclusion,
    MeasurementScale,
    Reference,
    ResultTable,
    SampleAccounting,
    StatisticalResult,
    VariableRole,
)
from axiom_engine.errors import EngineError
from axiom_engine.execution.context import ExecutionContext
from axiom_engine.mechanistic.templates import (
    SECONDS,
    Template,
    TimeUnit,
    check_bounds,
    convert,
    get_template,
)
from axiom_engine.stats.core import StatMethod, StrictConfig, column_schema, load_frame

MAX_POINTS = 2_000
MAX_OBS = 100_000
Method = Literal["LSODA", "RK45", "Radau", "BDF"]


class ParamValue(StrictConfig):
    value: float = Field(description="Value (initial guess when fitted)")
    unit: str = Field(min_length=1, max_length=40)
    fit: bool = Field(
        False, description="Estimate from data (empirical) instead of fixing it (structural)"
    )
    lower: float | None = Field(None, description="Search lower bound (same unit)")
    upper: float | None = Field(None, description="Search upper bound (same unit)")


class InitialValue(StrictConfig):
    value: float | None = Field(None, description="Initial state; empty = first observation")
    fit: bool = True
    lower: float | None = None
    upper: float | None = None


class SolverConfig(StrictConfig):
    method: Method = "LSODA"
    rtol: float = Field(1e-6, ge=1e-12, le=1e-2)
    atol: float = Field(1e-9, ge=1e-14, le=1e-2)


class _Base(StrictConfig):
    template: Literal["first_order_decay", "inventory_stock_flow"]
    time_unit: TimeUnit = Field("day", description="Model time unit")
    state_unit: str = Field(
        min_length=1, max_length=40, description="Unit of the state (e.g. units, %, mg/L)"
    )
    parameters: dict[str, ParamValue]
    solver: SolverConfig = Field(default_factory=SolverConfig)


class SimulateRequest(_Base):
    initial: float
    horizon: float = Field(gt=0, description="Simulated duration in model time units")
    points: int = Field(101, ge=2, le=MAX_POINTS)
    demand: list[tuple[float, float]] = Field(
        default_factory=list,
        max_length=MAX_POINTS,
        description="(time, rate) pairs for the inventory driver, in model units",
    )


class SimulationResult(BaseModel):
    model_config = ConfigDict(extra="forbid")

    template: str
    times: list[float]
    values: list[float]
    analytic: list[float] | None = None
    max_abs_error_vs_analytic: float | None = None
    solver: dict[str, Any]
    parameters_model_units: dict[str, float]
    time_unit: str
    state_unit: str
    structural_assumptions: list[str]


def _resolve(
    t: Template, raw: dict[str, ParamValue], time_unit: str, state_unit: str
) -> tuple[dict[str, float], dict[str, tuple[float, float]], list[str]]:
    """Model-unit values, model-unit search bounds and the names of fitted parameters."""
    names = {p.name for p in t.params}
    unknown = sorted(set(raw) - names)
    missing = sorted(names - set(raw))
    if unknown or missing:
        raise EngineError(
            "invalid_config",
            f"Template '{t.id}' takes parameters {sorted(names)}; unknown {unknown}, missing {missing}.",
        )
    values: dict[str, float] = {}
    bounds: dict[str, tuple[float, float]] = {}
    fitted: list[str] = []
    for p in t.params:
        pv = raw[p.name]
        v = convert(
            pv.value, pv.unit, p.dimension, time_unit=time_unit, state_unit=state_unit, name=p.name
        )
        check_bounds(p.name, v, p.lower, p.upper)
        lo = (
            p.lower
            if pv.lower is None
            else convert(
                pv.lower,
                pv.unit,
                p.dimension,
                time_unit=time_unit,
                state_unit=state_unit,
                name=p.name,
            )
        )
        hi = (
            p.upper
            if pv.upper is None
            else convert(
                pv.upper,
                pv.unit,
                p.dimension,
                time_unit=time_unit,
                state_unit=state_unit,
                name=p.name,
            )
        )
        lo, hi = max(lo, p.lower), min(hi, p.upper)
        if not lo <= v <= hi or lo >= hi:
            raise EngineError(
                "parameter_out_of_bounds",
                f"'{p.name}': value {pv.value} {pv.unit} must lie inside its search bounds, and the bounds must lie inside [{p.lower:g}, {p.upper:g}] (model units).",
                {"parameter": p.name},
            )
        values[p.name], bounds[p.name] = v, (lo, hi)
        if pv.fit:
            fitted.append(p.name)
    return values, bounds, fitted


def _driver(points: list[tuple[float, float]] | None) -> Any:
    if not points:
        return None
    arr = np.asarray(sorted(points), dtype=float)
    xs, ys = arr[:, 0], arr[:, 1]
    return lambda t: float(np.interp(t, xs, ys))


def solve(
    t: Template,
    params: dict[str, float],
    y0: float,
    times: Any,
    *,
    solver: SolverConfig,
    driver: Any,
) -> tuple[Any, dict[str, Any]]:
    from scipy.integrate import solve_ivp  # noqa: PLC0415

    times = np.asarray(times, dtype=float)
    if len(times) == 1:
        return np.asarray([y0]), {"method": solver.method, "nfev": 0, "status": "trivial"}
    sol = solve_ivp(
        lambda tt, y: t.rhs(tt, y, params, driver),
        (float(times[0]), float(times[-1])),
        [y0],
        method=solver.method,
        t_eval=times,
        rtol=solver.rtol,
        atol=solver.atol,
    )
    if not sol.success or sol.y.shape[1] != len(times) or not np.all(np.isfinite(sol.y[0])):
        raise EngineError(
            "solver_failed", f"The ODE solver ({solver.method}) failed: {sol.message}"
        )
    return sol.y[0], {
        "method": solver.method,
        "rtol": solver.rtol,
        "atol": solver.atol,
        "nfev": int(sol.nfev),
        "status": str(sol.message),
    }


def simulate(req: SimulateRequest) -> SimulationResult:
    t = get_template(req.template)
    params, _, _ = _resolve(t, req.parameters, req.time_unit, req.state_unit)
    if t.needs_driver and not req.demand:
        raise EngineError(
            "invalid_config", f"Template '{t.id}' needs {t.driver_name} values (time, rate)."
        )
    times = np.linspace(0.0, req.horizon, req.points)
    y, info = solve(
        t,
        params,
        req.initial,
        times,
        solver=req.solver,
        driver=_driver(req.demand) if t.needs_driver else None,
    )
    exact = t.analytic(times, req.initial, params) if t.analytic else None
    return SimulationResult(
        template=t.id,
        times=times.tolist(),
        values=y.tolist(),
        analytic=None if exact is None else exact.tolist(),
        max_abs_error_vs_analytic=None if exact is None else float(np.max(np.abs(y - exact))),
        solver=info,
        parameters_model_units=params,
        time_unit=req.time_unit,
        state_unit=req.state_unit,
        structural_assumptions=list(t.structural_assumptions),
    )


# --- calibration ------------------------------------------------------------------------
class MechFitConfig(_Base):
    time_column: str = Field(min_length=1, max_length=128)
    time_column_unit: TimeUnit | None = Field(
        None, description="Unit of a numeric time column (default: model time unit)"
    )
    state_column: str = Field(min_length=1, max_length=128)
    driver_column: str | None = Field(
        None, max_length=128, description="Inventory demand column (state unit per model time unit)"
    )
    initial: InitialValue = Field(default_factory=InitialValue)
    holdout_fraction: float = Field(0.2, ge=0.0, le=0.5)
    sensitivity: bool = True

    @model_validator(mode="after")
    def _driver_needed(self) -> MechFitConfig:
        if self.template == "inventory_stock_flow" and not self.driver_column:
            raise ValueError("the inventory template needs driver_column (demand)")
        return self


def _elapsed(values: Any, logical: LogicalType, time_unit: str, column_unit: str | None) -> Any:
    import datetime as dt  # noqa: PLC0415

    if logical in {LogicalType.DATE, LogicalType.TIMESTAMP, LogicalType.TIMESTAMP_TZ}:

        def secs(v: Any) -> float:
            if isinstance(v, dt.datetime):
                return (v if v.tzinfo else v.replace(tzinfo=dt.UTC)).timestamp()
            return float(dt.datetime(v.year, v.month, v.day, tzinfo=dt.UTC).timestamp())

        s = np.asarray([secs(v) for v in values])
        return (s - s.min()) / SECONDS[time_unit]
    f = np.asarray(values, dtype=float)
    return (f - f.min()) * SECONDS[column_unit or time_unit] / SECONDS[time_unit]


class MechFitMethod(StatMethod):
    id = "mech.fit"
    family = "mechanistic"
    title = "Mechanistic model calibration"
    purpose = "Fits a curated ODE / stock-flow template to observed data, evaluates it on held-out later observations and reports parameter uncertainty and sensitivity."
    roles = (
        VariableRole(
            name="time",
            description="Observation time",
            scales=[MeasurementScale.INTERVAL, MeasurementScale.RATIO],
        ),
        VariableRole(
            name="state",
            description="Observed state",
            scales=[MeasurementScale.INTERVAL, MeasurementScale.RATIO],
        ),
        VariableRole(
            name="driver",
            description="Exogenous input (inventory demand)",
            scales=[MeasurementScale.RATIO],
            min_count=0,
        ),
    )
    config_model = MechFitConfig
    assumptions = (
        Assumption(
            id="structure",
            statement="The template's equations describe the mechanism over the observed period (structural assumption, not tested by the fit).",
            assessable=True,
            diagnostic="residual autocorrelation and holdout error",
        ),
        Assumption(
            id="errors",
            statement="Observation errors are independent with constant variance (least squares).",
            assessable=True,
            diagnostic="lag-1 residual autocorrelation",
        ),
    )
    sample_requirements = (
        "Distinct observation times; at least (free parameters + 3) training points."
    )
    missing_policy = "Rows with a missing time, state (or driver) are excluded and counted."
    computation = "SciPy solve_ivp per residual evaluation inside least_squares (TRF, bounded); cost grows with observations × iterations."
    outputs = (
        "fitted parameters with SE/CI",
        "train and holdout errors",
        "trajectory",
        "sensitivity",
    )
    interpretation_rules = (
        "Fitted parameters are empirical estimates conditional on the template structure.",
        "A good fit does not show the mechanism is true; other structures may fit equally well.",
    )
    limitations = (
        "Standard errors are local and asymptotic (linearisation at the optimum).",
        "Only curated templates; a general model language is planned with a typed parser.",
        "In the inventory template the observed demand is treated as known in the holdout period.",
    )
    references = (
        Reference(
            citation="Virtanen, P. et al. (2020). SciPy 1.0. Nature Methods 17, 261–272 (solve_ivp, least_squares)."
        ),
        Reference(
            citation="Bates, D. M., & Watts, D. G. (1988). Nonlinear Regression Analysis and Its Applications. Wiley."
        ),
    )
    library = "scipy"

    def validate(self, schema: DatasetSchema, config: Any) -> list[Notice]:
        cfg: MechFitConfig = config
        t = get_template(cfg.template)
        _resolve(t, cfg.parameters, cfg.time_unit, cfg.state_unit)
        tc = column_schema(schema, cfg.time_column)
        if tc.logical_type not in NUMERIC_TYPES and tc.logical_type not in {
            LogicalType.DATE,
            LogicalType.TIMESTAMP,
            LogicalType.TIMESTAMP_TZ,
        }:
            raise EngineError(
                "invalid_variable",
                f"'{cfg.time_column}' must be a date, timestamp or number.",
                {"column": cfg.time_column},
            )
        for col, expected in (
            (cfg.state_column, cfg.state_unit),
            (cfg.driver_column, f"{cfg.state_unit}/{cfg.time_unit}"),
        ):
            if col is None:
                continue
            c = column_schema(schema, col)
            if c.logical_type not in NUMERIC_TYPES:
                raise EngineError("invalid_variable", f"'{col}' must be numeric.", {"column": col})
            if c.unit and c.unit.replace(" ", "") != expected.replace(" ", ""):
                raise EngineError(
                    "unit_mismatch",
                    f"'{col}' is declared in '{c.unit}', but the model expects '{expected}'. Convert the column or change the model units.",
                    {"column": col},
                )
        return []

    def execute(
        self, path: Path, schema: DatasetSchema, config: Any, ctx: ExecutionContext
    ) -> StatisticalResult:
        from scipy.optimize import least_squares  # noqa: PLC0415
        from scipy.stats import t as tdist  # noqa: PLC0415

        cfg: MechFitConfig = config
        tpl = get_template(cfg.template)
        params, bounds, fitted = _resolve(tpl, cfg.parameters, cfg.time_unit, cfg.state_unit)
        tlog = column_schema(schema, cfg.time_column).logical_type
        numeric = [cfg.state_column, *([cfg.driver_column] if cfg.driver_column else [])]
        temporal = tlog not in NUMERIC_TYPES
        frame = load_frame(
            path,
            schema,
            numeric + ([] if temporal else [cfg.time_column]),
            ctx,
            native=[cfg.time_column] if temporal else [],
        )
        if frame.n_rows > MAX_OBS:
            raise EngineError("too_many_rows", f"At most {MAX_OBS:,} observations.")
        valid = frame[cfg.state_column].valid & frame[cfg.time_column].valid
        if cfg.driver_column:
            valid &= frame[cfg.driver_column].valid
        excl = (
            [Exclusion(reason="missing time, state or driver", count=int((~valid).sum()))]
            if (~valid).any()
            else []
        )
        tt = _elapsed(
            frame[cfg.time_column].values[valid], tlog, cfg.time_unit, cfg.time_column_unit
        )
        order = np.argsort(tt, kind="stable")
        tt = tt[order]
        y = frame[cfg.state_column].values[valid][order].astype(float)
        if len(np.unique(tt)) != len(tt):
            raise EngineError(
                "duplicate_times",
                "Observation times must be distinct (aggregate repeated measurements first).",
            )
        drv_pts = (
            list(
                zip(
                    tt.tolist(),
                    frame[cfg.driver_column].values[valid][order].astype(float).tolist(),
                    strict=True,
                )
            )
            if cfg.driver_column
            else None
        )
        driver = _driver(drv_pts)
        n = len(tt)
        n_hold = math.ceil(n * cfg.holdout_fraction) if cfg.holdout_fraction > 0 else 0
        n_train = n - n_hold
        free = list(fitted) + (["initial"] if cfg.initial.fit else [])
        if n_train < len(free) + 3:
            raise EngineError(
                "too_few_rows",
                f"{n_train} training observations are too few for {len(free)} free quantities (need ≥ {len(free) + 3}).",
            )
        y0 = cfg.initial.value if cfg.initial.value is not None else float(y[0])
        ib = (
            cfg.initial.lower if cfg.initial.lower is not None else -np.inf,
            cfg.initial.upper if cfg.initial.upper is not None else np.inf,
        )
        if not ib[0] <= y0 <= ib[1]:
            raise EngineError(
                "parameter_out_of_bounds", "The initial state lies outside its bounds."
            )
        x0 = np.asarray(
            [params[f] for f in fitted] + ([y0] if cfg.initial.fit else []), dtype=float
        )
        lo = np.asarray([bounds[f][0] for f in fitted] + ([ib[0]] if cfg.initial.fit else []))
        hi = np.asarray([bounds[f][1] for f in fitted] + ([ib[1]] if cfg.initial.fit else []))
        t_train, y_train = tt[:n_train], y[:n_train]

        def unpack(theta: Any) -> tuple[dict[str, float], float]:
            p = dict(params)
            for i, f in enumerate(fitted):
                p[f] = float(theta[i])
            return p, float(theta[-1]) if cfg.initial.fit else y0

        def residuals(theta: Any) -> Any:
            ctx.check_cancelled()
            p, s0 = unpack(theta)
            sim, _ = solve(tpl, p, s0, t_train, solver=cfg.solver, driver=driver)
            return sim - y_train

        if free:
            fit = least_squares(
                residuals,
                x0,
                bounds=(lo, hi),
                method="trf",
                x_scale="jac",
                max_nfev=2000,
                # Finite-difference steps must exceed the ODE solver's error level, or the
                # Jacobian is solver noise (found by the inventory recovery test).
                diff_step=max(1e-6, math.sqrt(cfg.solver.rtol)),
            )
            if not fit.success and fit.status <= 0:
                raise EngineError("fit_failed", f"Calibration did not converge: {fit.message}")
            theta, jac, resid = fit.x, fit.jac, fit.fun
        else:
            theta, jac, resid = x0, np.zeros((n_train, 0)), residuals(x0)
        p_hat, s0_hat = unpack(theta)
        dof = n_train - len(free)
        ssr = float(np.sum(resid**2))
        s2 = ssr / dof if dof > 0 else float("nan")
        se: list[float | None] = [None] * len(free)
        se_reason = None
        corr_flag = None
        if free:
            jtj = jac.T @ jac
            if np.linalg.cond(jtj) > 1e12:
                se_reason = "not identifiable from these data (singular information matrix)"
            else:
                cov = s2 * np.linalg.inv(jtj)
                se = [float(math.sqrt(v)) if v > 0 else None for v in np.diag(cov)]
                d = np.sqrt(np.clip(np.diag(cov), 1e-300, None))
                corr = cov / np.outer(d, d)
                np.fill_diagonal(corr, 0.0)
                if corr.size and np.max(np.abs(corr)) > 0.95:
                    a, b = (int(v) for v in np.unravel_index(np.argmax(np.abs(corr)), corr.shape))
                    corr_flag = (free[a], free[b], float(corr[a, b]))
        tq = float(tdist.ppf(0.975, dof)) if dof > 0 else float("nan")
        full, _ = solve(tpl, p_hat, s0_hat, tt, solver=cfg.solver, driver=driver)
        err_train = full[:n_train] - y_train
        err_hold = full[n_train:] - y[n_train:]
        persistence = y[n_train - 1] - y[n_train:] if n_hold else np.asarray([])
        dim_unit = {
            "rate": f"1/{cfg.time_unit}",
            "state_rate": f"{cfg.state_unit}/{cfg.time_unit}",
            "state": cfg.state_unit,
        }
        units = {
            p.name: dim_unit[p.dimension] for p in tpl.params
        }  # model units (values converted)
        estimates: list[Estimate] = []
        prow: list[list[Any]] = []
        checks: list[AssumptionCheck] = []
        at_bound: list[str] = []
        for i, name in enumerate(free):
            val = float(theta[i])
            s = se[i]
            unit = cfg.state_unit if name == "initial" else units[name]
            estimates.append(
                Estimate(
                    name=f"{name} (empirical estimate)",
                    value=val,
                    se=s,
                    ci_low=None if s is None else val - tq * s,
                    ci_high=None if s is None else val + tq * s,
                    ci_level=0.95 if s is not None else None,
                    ci_method="t, Jacobian-based (local, asymptotic)" if s is not None else None,
                    unit=unit,
                    undefined_reason=None
                    if s is not None
                    else (se_reason or "standard error undefined"),
                )
            )
            if np.isclose(val, lo[i], rtol=1e-6, atol=1e-12) or np.isclose(
                val, hi[i], rtol=1e-6, atol=1e-12
            ):
                at_bound.append(name)
        for name in fitted + (["initial"] if cfg.initial.fit else []):
            idx = free.index(name)
            prow.append(
                [
                    name,
                    float(theta[idx]),
                    cfg.state_unit if name == "initial" else units[name],
                    "empirical (fitted)",
                    se[idx],
                    None if name == "initial" else bounds[name][0],
                    None if name == "initial" else bounds[name][1],
                ]
            )
        for p in tpl.params:
            if p.name not in fitted:
                prow.append(
                    [
                        p.name,
                        params[p.name],
                        units[p.name],
                        "structural (fixed by you)",
                        None,
                        None,
                        None,
                    ]
                )
        if not cfg.initial.fit:
            prow.append(
                ["initial", y0, cfg.state_unit, "structural (fixed by you)", None, None, None]
            )
        if at_bound:
            checks.append(
                AssumptionCheck(
                    assumption_id="bounds",
                    method="fitted value at a search bound",
                    finding="evidence_against",
                    note=f"{', '.join(at_bound)} ended at a bound: the estimate is constrained by the bound, not by the data.",
                )
            )
        if corr_flag:
            checks.append(
                AssumptionCheck(
                    assumption_id="identifiability",
                    method="parameter correlation from (JᵀJ)⁻¹",
                    statistic=corr_flag[2],
                    finding="evidence_against",
                    note=f"{corr_flag[0]} and {corr_flag[1]} are almost perfectly correlated ({corr_flag[2]:.3f}); the data cannot separate them well.",
                )
            )
        elif se_reason:
            checks.append(
                AssumptionCheck(
                    assumption_id="identifiability",
                    method="condition number of JᵀJ",
                    finding="evidence_against",
                    note=se_reason,
                )
            )
        if len(err_train) > 3:
            r1 = (
                float(np.corrcoef(err_train[:-1], err_train[1:])[0, 1])
                if np.std(err_train) > 0
                else 0.0
            )
            checks.append(
                AssumptionCheck(
                    assumption_id="errors",
                    method="lag-1 autocorrelation of training residuals",
                    statistic=r1,
                    finding="evidence_against" if abs(r1) > 0.5 else "no_evidence_against",
                    note=(
                        "Residuals are strongly autocorrelated: systematic misfit, which points at the model structure."
                        if abs(r1) > 0.5
                        else "No strong residual autocorrelation (this does not validate the structure)."
                    ),
                )
            )
        if tpl.analytic is not None:
            exact = tpl.analytic(tt, s0_hat, p_hat)
            gap = float(np.max(np.abs(full - exact)))
            scale = max(1.0, float(np.max(np.abs(exact))))
            checks.append(
                AssumptionCheck(
                    assumption_id="solver_accuracy",
                    method=f"numerical ({cfg.solver.method}) vs analytic solution",
                    statistic=gap,
                    finding="no_evidence_against" if gap <= 1e-4 * scale else "evidence_against",
                    note=f"Maximum absolute difference {gap:.3g} {cfg.state_unit}.",
                )
            )
        metrics = [["training RMSE", float(np.sqrt(np.mean(err_train**2))), n_train]]
        if n_hold:
            metrics += [
                ["holdout RMSE (model)", float(np.sqrt(np.mean(err_hold**2))), n_hold],
                ["holdout MAE (model)", float(np.mean(np.abs(err_hold))), n_hold],
                [
                    "holdout RMSE (persistence: last training value)",
                    float(np.sqrt(np.mean(persistence**2))),
                    n_hold,
                ],
            ]
        tables = [
            ResultTable(
                name="parameters",
                columns=[
                    "parameter",
                    "value",
                    "unit",
                    "role",
                    "se",
                    "search_lower",
                    "search_upper",
                ],
                rows=prow,
                note="Structural = fixed by you (an assumption). Empirical = estimated from the training data (with uncertainty).",
            ),
            ResultTable(
                name="fit_metrics",
                columns=["metric", "value", "n"],
                rows=metrics,
                note="Holdout = the latest observations, never used in calibration.",
            ),
        ]
        step = max(1, n // MAX_POINTS)
        tables.append(
            ResultTable(
                name="trajectory",
                columns=["time", "observed", "model", "split"],
                rows=[
                    [
                        float(tt[i]),
                        float(y[i]),
                        float(full[i]),
                        "train" if i < n_train else "holdout",
                    ]
                    for i in range(0, n, step)
                ],
                truncated=step > 1,
                note=f"Time in {cfg.time_unit} since the first observation; state in {cfg.state_unit}.",
            )
        )
        if cfg.sensitivity:
            rows: list[list[Any]] = []
            for p in tpl.params:
                base_v = p_hat[p.name]
                h = max(abs(base_v) * 0.01, 1e-8)
                up = dict(p_hat)
                up[p.name] = base_v + h
                try:
                    yu, _ = solve(tpl, up, s0_hat, tt, solver=cfg.solver, driver=driver)
                except EngineError:
                    rows.append([p.name, None, None, None])
                    continue
                dyn = (yu - full) / h
                with np.errstate(divide="ignore", invalid="ignore"):
                    norm = np.where(np.abs(full) > 1e-12, dyn * base_v / full, np.nan)
                lo10, hi10 = dict(p_hat), dict(p_hat)
                lo10[p.name], hi10[p.name] = base_v * 0.9, base_v * 1.1
                end: list[float | None] = []
                for pp in (lo10, hi10):
                    try:
                        end.append(
                            float(
                                solve(tpl, pp, s0_hat, tt, solver=cfg.solver, driver=driver)[0][-1]
                            )
                        )
                    except EngineError:
                        end.append(None)
                rows.append(
                    [
                        p.name,
                        float(np.nanmean(np.abs(norm))) if np.any(np.isfinite(norm)) else None,
                        end[0],
                        end[1],
                    ]
                )
            tables.append(
                ResultTable(
                    name="sensitivity",
                    columns=[
                        "parameter",
                        "mean |normalised sensitivity|",
                        "final state at −10 %",
                        "final state at +10 %",
                    ],
                    rows=rows,
                    note=f"Local, at the fitted values. Normalised sensitivity = (∂X/∂p)·(p/X), averaged over observation times; baseline final state {float(full[-1]):.4g} {cfg.state_unit}.",
                )
            )
        interp = [
            f"Template '{tpl.title}': "
            + "; ".join(tpl.equations[:2])
            + ". These equations are structural assumptions, not findings.",
            (
                "Empirical estimates: "
                + ", ".join(
                    f"{e.name.split(' ')[0]} = {e.value:.4g} {e.unit or ''}" for e in estimates
                )
                + "."
            )
            if estimates
            else "No parameters were fitted (pure simulation with your fixed values).",
            f"Training RMSE {metrics[0][1]:.4g} {cfg.state_unit}"
            + (
                f"; holdout RMSE {metrics[1][1]:.4g} vs persistence {metrics[3][1]:.4g} on the {n_hold} latest observations."
                if n_hold
                else "; no holdout requested (fit quality only)."
            ),
            "A good fit does not establish that this mechanism is the true one; different structures can fit the same data.",
        ]
        return StatisticalResult(
            analysis_kind="mechanistic_fit",
            variables={
                "time": [cfg.time_column],
                "state": [cfg.state_column],
                **({"driver": [cfg.driver_column]} if cfg.driver_column else {}),
            },
            sample=SampleAccounting(
                n_rows=frame.n_rows, n_used=n, exclusions=excl, missing_policy=self.missing_policy
            ),
            estimates=estimates,
            tables=tables,
            assumption_checks=checks,
            interpretation=interp,
            charts={
                "trajectory": {
                    "time": [r[0] for r in tables[2].rows],
                    "observed": [r[1] for r in tables[2].rows],
                    "model": [r[2] for r in tables[2].rows],
                    "holdout_from": float(tt[n_train]) if n_hold else None,
                    "time_unit": cfg.time_unit,
                    "state_unit": cfg.state_unit,
                }
            },
        )
