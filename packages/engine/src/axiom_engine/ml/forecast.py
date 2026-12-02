"""Univariate forecasting with rolling-origin backtests (P4.3).

* The series is one value per regular period. Frequency is inferred (or declared); gaps are
  refused unless the user declares that empty periods of a *summed* quantity are zero.
* Models: naive, seasonal naive (baselines, always evaluated), ETS (statsmodels ``ETSModel``)
  and ARIMA/SARIMA (statsmodels ``ARIMA``) with user-declared structure.
* Evaluation: rolling-origin backtest — at each origin a model is re-fitted on data strictly
  before the origin and forecasts the next ``horizon`` periods; MAE/RMSE and empirical
  interval coverage are computed over all held-out (origin, step) pairs. No random split.
* Output distinguishes ``history``, in-sample ``fitted`` values, held-out ``backtest``
  forecasts and the future ``forecast``.

Interval methodology:
* naive: ŷ_{T+h} = y_T, σ_h = σ̂ √h; seasonal naive: ŷ_{T+h} = y_{T+h−m(k+1)},
  σ_h = σ̂ √(k+1), k = ⌊(h−1)/m⌋ (Hyndman & Athanasopoulos, FPP3 §5.5); σ̂ is the root mean
  square of the one-step (seasonal) naive residuals; normal quantiles.
* ETS: statsmodels analytic intervals for additive-error models without multiplicative
  seasonality; otherwise 1,000 seeded simulated paths.
* ARIMA: statsmodels state-space forecast variance (includes innovation variance); normal.
All intervals assume the fitted model is correct and errors are uncorrelated; they omit
parameter and model-selection uncertainty. Empirical coverage in the backtest is reported.
"""

from __future__ import annotations

import datetime as dt
import math
import time
import warnings
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from axiom_engine.contracts.envelope import Notice
from axiom_engine.contracts.ml import (
    CandidateResult,
    ForecastConfig,
    MetricValue,
    ModelCard,
    ModelResult,
)
from axiom_engine.contracts.schema import (
    NUMERIC_TYPES,
    DatasetSchema,
    LogicalType,
    quote_ident,
    quote_literal,
)
from axiom_engine.contracts.stats import AssumptionCheck, Exclusion, ResultTable, SampleAccounting
from axiom_engine.errors import EngineError
from axiom_engine.execution.context import ExecutionContext
from axiom_engine.ml.train import TrainOutput
from axiom_engine.stats.core import column_schema, require_stats

DEFAULT_SEASON = {"hour": 24, "day": 7, "week": 52, "month": 12, "quarter": 4, "year": None}
FREQS = ("hour", "day", "week", "month", "quarter", "year")
MAX_PERIODS = 100_000
SEED = 20_240_601  # simulation seed for ETS paths (recorded)


# --- periods ---------------------------------------------------------------------------
def _index(t: dt.datetime, freq: str) -> int:
    if freq == "hour":
        return int((t - dt.datetime(1970, 1, 1)).total_seconds() // 3600)
    if freq in {"day", "week"}:
        days = (t.date() - dt.date(1970, 1, 1)).days
        return days if freq == "day" else days // 7
    if freq == "month":
        return t.year * 12 + t.month - 1
    if freq == "quarter":
        return t.year * 4 + (t.month - 1) // 3
    return t.year


def _on_grid(ts: list[dt.datetime], freq: str) -> bool:
    a = ts[0]
    for t in ts:
        if freq == "hour" and (t.minute, t.second, t.microsecond) != (0, 0, 0):
            return False
        if freq != "hour" and t.time() != a.time():
            return False
        if freq == "week" and t.weekday() != a.weekday():
            return False
        if freq in {"month", "quarter", "year"} and t.day != a.day:
            return False
        if freq == "quarter" and (t.month - a.month) % 3:
            return False
        if freq == "year" and t.month != a.month:
            return False
    return True


def _add(t: dt.datetime, freq: str, k: int) -> dt.datetime:
    if freq == "hour":
        return t + dt.timedelta(hours=k)
    if freq == "day":
        return t + dt.timedelta(days=k)
    if freq == "week":
        return t + dt.timedelta(weeks=k)
    months = {"month": 1, "quarter": 3, "year": 12}[freq] * k
    m0 = t.year * 12 + t.month - 1 + months
    y, m = divmod(m0, 12)
    import calendar  # noqa: PLC0415

    day = min(t.day, calendar.monthrange(y, m + 1)[1])
    return t.replace(year=y, month=m + 1, day=day)


def _label(t: dt.datetime, is_date: bool) -> str:
    return t.date().isoformat() if is_date else t.isoformat()


@dataclass
class Series:
    times: list[dt.datetime]
    values: Any  # float64 ndarray
    freq: str
    is_date: bool
    exclusions: list[Exclusion]
    filled: int
    n_rows: int


def load_series(
    path: Path, schema: DatasetSchema, cfg: ForecastConfig, ctx: ExecutionContext
) -> Series:
    require_stats()
    import numpy as np  # noqa: PLC0415

    tcol = column_schema(schema, cfg.time_column)
    vcol = column_schema(schema, cfg.value_column)
    if tcol.logical_type not in {LogicalType.DATE, LogicalType.TIMESTAMP, LogicalType.TIMESTAMP_TZ}:
        raise EngineError(
            "invalid_time_column",
            f"'{cfg.time_column}' must be a date or timestamp column.",
            {"column": cfg.time_column},
        )
    if vcol.logical_type not in NUMERIC_TYPES:
        raise EngineError(
            "invalid_variable",
            f"'{cfg.value_column}' must be numeric.",
            {"column": cfg.value_column},
        )
    is_date = tcol.logical_type is LogicalType.DATE
    t, v = quote_ident(cfg.time_column), quote_ident(cfg.value_column)
    src = f"read_parquet({quote_literal(str(path))})"
    # Timezone-aware instants are analysed on the UTC timeline (explicit, documented).
    tt = (
        f"timezone('UTC', {t})"
        if tcol.logical_type is LogicalType.TIMESTAMP_TZ
        else f"CAST({t} AS TIMESTAMP)"
    )
    with ctx.connect() as con:
        n_rows = int((con.execute(f"SELECT count(*) FROM {src}").fetchone() or [0])[0])
        null_t = int(
            (con.execute(f"SELECT count(*) FROM {src} WHERE {t} IS NULL").fetchone() or [0])[0]
        )
        null_v = int(
            (
                con.execute(
                    f"SELECT count(*) FROM {src} WHERE {t} IS NOT NULL AND ({v} IS NULL OR NOT isfinite(CAST({v} AS DOUBLE)))"
                ).fetchone()
                or [0]
            )[0]
        )
        where = f"{t} IS NOT NULL AND {v} IS NOT NULL AND isfinite(CAST({v} AS DOUBLE))"
        if cfg.aggregation == "none":
            rows = con.execute(
                f"SELECT {tt} AS p, CAST({v} AS DOUBLE) FROM {src} WHERE {where} ORDER BY p"
            ).fetchall()
            dup = len(rows) - len({r[0] for r in rows})
            if dup:
                raise EngineError(
                    "duplicate_timestamps",
                    f"{dup} repeated timestamps; choose an aggregation (sum or mean) and a frequency.",
                )
        else:
            unit = cfg.frequency
            agg = "sum" if cfg.aggregation == "sum" else "avg"
            rows = con.execute(
                f"SELECT date_trunc('{unit}', {tt}) AS p, {agg}(CAST({v} AS DOUBLE)) FROM {src} WHERE {where} GROUP BY p ORDER BY p"
            ).fetchall()
    exclusions = [
        e
        for e in (
            Exclusion(reason="missing time", count=null_t),
            Exclusion(reason="missing or non-finite value", count=null_v),
        )
        if e.count
    ]
    if len(rows) < 3:
        raise EngineError("series_too_short", f"Only {len(rows)} usable periods.")
    if len(rows) > MAX_PERIODS:
        raise EngineError(
            "too_many_rows",
            f"{len(rows):,} periods exceed the forecasting limit of {MAX_PERIODS:,}; aggregate to a coarser frequency.",
        )
    times = [
        r[0] if isinstance(r[0], dt.datetime) else dt.datetime.combine(r[0], dt.time())
        for r in rows
    ]
    vals = np.asarray([r[1] for r in rows], dtype=np.float64)
    freq: str = cfg.frequency
    if freq == "auto":
        freq = next(
            (
                f
                for f in FREQS
                if _on_grid(times, f)
                and float(np.median(np.diff([_index(x, f) for x in times]))) == 1.0
            ),
            "",
        )
        if not freq:
            raise EngineError(
                "irregular_series",
                "Could not infer a regular frequency (hour/day/week/month/quarter/year). Declare the frequency and an aggregation.",
            )
    elif not _on_grid(times, freq):
        raise EngineError(
            "irregular_series",
            f"Timestamps are not aligned to a regular {freq} grid; aggregate with this frequency.",
        )
    idx = [_index(x, freq) for x in times]
    if len(set(idx)) != len(idx):
        raise EngineError(
            "duplicate_timestamps", f"Several timestamps fall in the same {freq}; aggregate them."
        )
    full = range(idx[0], idx[-1] + 1)
    filled = 0
    if len(full) != len(idx):
        missing = len(full) - len(idx)
        if cfg.empty_periods == "refuse":
            present = set(idx)
            first = [
                _label(_add(times[0], freq, i - idx[0]), is_date) for i in full if i not in present
            ][:5]
            raise EngineError(
                "series_gaps",
                f"{missing} periods have no data (first: {', '.join(first)}). Forecast models need a gap-free series; set empty_periods='zero' only if no rows means zero for a summed quantity.",
                {"missing": missing},
            )
        pos = {i: k for k, i in enumerate(idx)}
        vals = np.asarray([vals[pos[i]] if i in pos else 0.0 for i in full], dtype=np.float64)
        times = [_add(times[0], freq, i - idx[0]) for i in full]
        filled = missing
    return Series(times, vals, freq, is_date, exclusions, filled, n_rows)


# --- models ----------------------------------------------------------------------------
@dataclass
class Fitted:
    forecast: Callable[[int, float], tuple[Any, Any, Any]]  # (h, level) -> mean, lo, hi
    fitted: Any  # in-sample one-step fitted values (NaN where undefined)
    state: Any  # picklable object for the model bundle
    interval_method: str


def _z(level: float) -> float:
    from scipy.stats import norm  # noqa: PLC0415

    return float(norm.ppf(0.5 + level / 2))


def _naive(y: Any, m: int) -> Fitted:
    """Seasonal naive with period m (m = 1 is the naive method)."""
    import numpy as np  # noqa: PLC0415

    if len(y) <= m:
        raise ValueError(f"needs more than {m} observations")
    resid = y[m:] - y[:-m]
    sigma = float(np.sqrt(np.mean(resid**2)))
    last = y[-m:].copy()
    fitted = np.concatenate([np.full(m, np.nan), y[:-m]])

    def fc(h: int, level: float) -> tuple[Any, Any, Any]:
        steps = np.arange(1, h + 1)
        k = (steps - 1) // m
        mean = last[(steps - 1) % m]
        sd = sigma * np.sqrt(k + 1 if m > 1 else steps)
        z = _z(level)
        return mean, mean - z * sd, mean + z * sd

    return Fitted(
        fc,
        fitted,
        {"kind": "naive", "m": m, "last": last, "sigma": sigma},
        "normal; σ̂√h (naive) or σ̂√(k+1) (seasonal naive), σ̂ = RMS of one-step residuals",
    )


def _ets(y: Any, m: int | None, cfg: ForecastConfig) -> Fitted:
    import numpy as np  # noqa: PLC0415
    from statsmodels.tsa.exponential_smoothing.ets import ETSModel  # noqa: PLC0415

    seasonal = None if cfg.ets.seasonal == "none" or not m else cfg.ets.seasonal
    if seasonal == "mul" and np.any(y <= 0):
        raise ValueError("multiplicative seasonality needs strictly positive values")
    if seasonal and len(y) < 2 * (m or 0) + 2:
        raise ValueError(
            f"seasonal ETS needs at least two full seasons ({2 * (m or 0) + 2} periods)"
        )
    trend = None if cfg.ets.trend == "none" else "add"
    import pandas as pd  # noqa: PLC0415

    model = ETSModel(
        pd.Series(y, dtype="float64"),
        error="add",
        trend=trend,
        damped_trend=bool(trend and cfg.ets.damped),
        seasonal=seasonal,
        seasonal_periods=m if seasonal else None,
    )
    res = model.fit(disp=False)
    simulated = seasonal == "mul"

    def fc(h: int, level: float) -> tuple[Any, Any, Any]:
        n = len(y)
        kw: dict[str, Any] = (
            {"method": "simulated", "simulate_repetitions": 1000, "random_state": SEED}
            if simulated
            else {}
        )
        frame = res.get_prediction(start=n, end=n + h - 1, **kw).summary_frame(alpha=1 - level)
        return frame["mean"].to_numpy(), frame["pi_lower"].to_numpy(), frame["pi_upper"].to_numpy()

    method = "simulated (1,000 seeded paths)" if simulated else "analytic (statsmodels)"
    return Fitted(fc, np.asarray(res.fittedvalues, dtype=float), res, method)


def _series(y: Any) -> Any:
    import pandas as pd  # noqa: PLC0415

    return pd.Series(y, dtype="float64")


def _arima(y: Any, m: int | None, cfg: ForecastConfig) -> Fitted:
    import numpy as np  # noqa: PLC0415
    from statsmodels.tsa.arima.model import ARIMA  # noqa: PLC0415

    so = cfg.arima.seasonal_order
    seasonal = (*so, m) if any(so) and m else (0, 0, 0, 0)
    if any(so) and not m:
        raise ValueError("a seasonal ARIMA order needs a season length")
    res = ARIMA(_series(y), order=cfg.arima.order, seasonal_order=seasonal).fit()

    def fc(h: int, level: float) -> tuple[Any, Any, Any]:
        f = res.get_forecast(h).summary_frame(alpha=1 - level)
        return f["mean"].to_numpy(), f["mean_ci_lower"].to_numpy(), f["mean_ci_upper"].to_numpy()

    fitted = np.array(res.fittedvalues, dtype=float)  # copy: statsmodels returns read-only
    d = cfg.arima.order[1] + (so[1] * (m or 0) if any(so) else 0)
    fitted[:d] = np.nan  # differencing start-up: not genuine one-step fits
    return Fitted(fc, fitted, res, "normal; state-space forecast variance (statsmodels)")


TITLES = {
    "naive": "Naive (last value)",
    "seasonal_naive": "Seasonal naive",
    "ets": "Exponential smoothing (ETS)",
    "arima": "ARIMA",
}


def _fit(model_id: str, y: Any, m: int | None, cfg: ForecastConfig) -> Fitted:
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")  # convergence warnings are surfaced via backtest error
        if model_id == "naive":
            return _naive(y, 1)
        if model_id == "seasonal_naive":
            if not m:
                raise ValueError("no season length for this frequency")
            return _naive(y, m)
        if model_id == "ets":
            return _ets(y, m, cfg)
        return _arima(y, m, cfg)


def forecast_from_bundle(
    bundle: dict[str, Any], horizon: int | None = None
) -> tuple[Any, Any, Any]:
    """Re-issue the stored forecast from a reloaded bundle (reproducibility check)."""
    import numpy as np  # noqa: PLC0415

    state = bundle["state"]
    h = horizon or bundle["horizon"]
    level = bundle["interval_level"]
    if isinstance(state, dict) and state.get("kind") == "naive":
        m, last, sigma = state["m"], state["last"], state["sigma"]
        steps = np.arange(1, h + 1)
        k = (steps - 1) // m
        mean = last[(steps - 1) % m]
        sd = sigma * np.sqrt(k + 1 if m > 1 else steps)
        z = _z(level)
        return mean, mean - z * sd, mean + z * sd
    if bundle["model_id"] == "ets":
        n = int(state.model.nobs)
        kw: dict[str, Any] = (
            {"method": "simulated", "simulate_repetitions": 1000, "random_state": SEED}
            if state.model.seasonal == "mul"
            else {}
        )
        f = state.get_prediction(start=n, end=n + h - 1, **kw).summary_frame(alpha=1 - level)
        return f["mean"].to_numpy(), f["pi_lower"].to_numpy(), f["pi_upper"].to_numpy()
    f = state.get_forecast(h).summary_frame(alpha=1 - level)
    return f["mean"].to_numpy(), f["mean_ci_lower"].to_numpy(), f["mean_ci_upper"].to_numpy()


# --- training --------------------------------------------------------------------------
def train_forecast(
    path: Path, schema: DatasetSchema, cfg: ForecastConfig, ctx: ExecutionContext
) -> TrainOutput:
    import numpy as np  # noqa: PLC0415
    import pandas as pd  # noqa: PLC0415

    s = load_series(path, schema, cfg, ctx)
    y, n, h = s.values, len(s.values), cfg.horizon
    m = cfg.season_length or DEFAULT_SEASON[s.freq]
    models = list(dict.fromkeys(["naive", *(["seasonal_naive"] if m else []), *cfg.models]))
    seasonal_needed = any(x == "seasonal_naive" for x in models) or (
        cfg.ets.seasonal != "none" and "ets" in models
    )
    min_train = max(10, 2 * m + 2 if (m and seasonal_needed) else 10)
    step = cfg.backtest.step or 1
    origins = [n - h - i * step for i in reversed(range(cfg.backtest.origins))]
    if origins[0] < min_train:
        raise EngineError(
            "series_too_short",
            f"{n} periods are too few for {cfg.backtest.origins} backtest origins (step {step}) with horizon {h}: the first origin would train on {origins[0]} periods; at least {min_train} are needed. Reduce origins/horizon or provide more history.",
        )
    level = cfg.interval_level
    candidates: list[CandidateResult] = []
    backtests: dict[str, list[tuple[int, Any, Any, Any]]] = {}
    for mid in models:
        started = time.perf_counter()
        rec: list[tuple[int, Any, Any, Any]] = []
        failure = None
        for o in origins:
            ctx.check_cancelled()
            try:
                f = _fit(mid, y[:o], m, cfg)
                mean, lo, hi = f.forecast(h, level)
            except (ValueError, np.linalg.LinAlgError) as exc:
                failure = f"origin {o}: {exc}"[:300]
                break
            if not np.all(np.isfinite(mean)):
                failure = f"origin {o}: non-finite forecast"
                break
            rec.append((o, mean, lo, hi))
        if failure:
            candidates.append(
                CandidateResult(
                    model_id=mid,
                    title=TITLES[mid],
                    library="axiom" if "naive" in mid else "statsmodels",
                    params={},
                    is_baseline="naive" in mid,
                    failed_reason=failure,
                )
            )
            continue
        err = np.concatenate([y[o : o + h] - mean for o, mean, _, _ in rec])
        inside = np.concatenate(
            [(y[o : o + h] >= lo) & (y[o : o + h] <= hi) for o, _, lo, hi in rec]
        )
        candidates.append(
            CandidateResult(
                model_id=mid,
                title=TITLES[mid],
                library="axiom" if "naive" in mid else "statsmodels",
                params=_params(mid, m, cfg),
                test=[
                    MetricValue(
                        name="mae", value=float(np.mean(np.abs(err))), higher_is_better=False
                    ),
                    MetricValue(
                        name="rmse", value=float(np.sqrt(np.mean(err**2))), higher_is_better=False
                    ),
                    MetricValue(
                        name="interval_coverage",
                        value=float(np.mean(inside)),
                        higher_is_better=True,
                        ci_level=level,
                        ci_method=f"share of {len(inside)} held-out values inside the {level:.0%} interval (nominal {level:.0%})",
                    ),
                ],
                is_baseline="naive" in mid,
                fit_seconds=round(time.perf_counter() - started, 3),
            )
        )
        backtests[mid] = rec
    ok = [c for c in candidates if c.failed_reason is None]
    if not ok:
        raise EngineError(
            "training_failed",
            "No forecasting model could be backtested: "
            + "; ".join(f"{c.model_id}: {c.failed_reason}" for c in candidates),
        )
    best = min(ok, key=lambda c: c.test[0].value if c.test[0].value is not None else math.inf)
    best.selected = True
    base = next((c for c in ok if c.model_id == "seasonal_naive"), None) or next(
        c for c in ok if c.model_id == "naive"
    )
    final = _fit(best.model_id, y, m, cfg)
    mean, lo, hi = final.forecast(h, level)
    future = [_add(s.times[-1], s.freq, k) for k in range(1, h + 1)]

    def lab(t: dt.datetime) -> str:
        return _label(t, s.is_date)

    rows_out: list[dict[str, Any]] = [
        {
            "period": lab(t),
            "kind": "history",
            "model": None,
            "origin": None,
            "step": None,
            "value": float(v),
            "lower": None,
            "upper": None,
        }
        for t, v in zip(s.times, y, strict=True)
    ]
    rows_out += [
        {
            "period": lab(t),
            "kind": "fitted",
            "model": best.model_id,
            "origin": None,
            "step": None,
            "value": float(v),
            "lower": None,
            "upper": None,
        }
        for t, v in zip(s.times, final.fitted, strict=True)
        if math.isfinite(v)
    ]
    for mid, rec in backtests.items():
        for o, bm, bl, bh in rec:
            for j in range(h):
                rows_out.append(
                    {
                        "period": lab(s.times[o + j]),
                        "kind": "backtest",
                        "model": mid,
                        "origin": lab(s.times[o]),
                        "step": j + 1,
                        "value": float(bm[j]),
                        "lower": float(bl[j]),
                        "upper": float(bh[j]),
                    }
                )
    rows_out += [
        {
            "period": lab(t),
            "kind": "forecast",
            "model": best.model_id,
            "origin": lab(future[0]),
            "step": j + 1,
            "value": float(mean[j]),
            "lower": float(lo[j]),
            "upper": float(hi[j]),
        }
        for j, t in enumerate(future)
    ]
    predictions = pd.DataFrame(rows_out)

    horizon_rows = []
    for j in range(h):
        row: list[Any] = [j + 1]
        for c in ok:
            rec = backtests[c.model_id]
            row.append(float(np.mean([abs(y[o + j] - bm[j]) for o, bm, _, _ in rec])))
        horizon_rows.append(row)
    tail = slice(max(0, n - 400), n)
    sel_bt = backtests[best.model_id][-1]
    charts: dict[str, Any] = {
        "series": {
            "periods": [lab(t) for t in s.times[tail]],
            "history": [float(v) for v in y[tail]],
            "fitted": [float(v) if math.isfinite(v) else None for v in final.fitted[tail]],
            "fitted_model": best.model_id,
        },
        "backtest": {
            "origin": lab(s.times[sel_bt[0]]),
            "periods": [lab(s.times[sel_bt[0] + j]) for j in range(h)],
            "mean": [float(v) for v in sel_bt[1]],
            "lower": [float(v) for v in sel_bt[2]],
            "upper": [float(v) for v in sel_bt[3]],
            "model": best.model_id,
        },
        "forecast": {
            "periods": [lab(t) for t in future],
            "mean": [float(v) for v in mean],
            "lower": [float(v) for v in lo],
            "upper": [float(v) for v in hi],
            "level": level,
            "model": best.model_id,
        },
    }
    cov = best.test[2].value or 0.0
    n_cov = len(backtests[best.model_id]) * h
    checks = [
        AssumptionCheck(
            assumption_id="temporal_order",
            method="each backtest origin fits only on periods before it",
            statistic=0.0,
            finding="no_evidence_against",
            note=f"{len(origins)} origins from {lab(s.times[origins[0]])} to {lab(s.times[origins[-1]])}; step {step}; horizon {h}.",
        ),
        AssumptionCheck(
            assumption_id="regular_series",
            method=f"{s.freq} grid, gap check",
            statistic=float(s.filled),
            finding="no_evidence_against" if not s.filled else "not_assessed",
            note=(
                f"{s.filled} empty periods filled with 0 (declared)." if s.filled else "No gaps."
            ),
        ),
        AssumptionCheck(
            assumption_id="interval_calibration",
            method="empirical coverage of backtest intervals",
            statistic=cov,
            finding="evidence_against" if n_cov >= 20 and cov < level - 0.15 else "not_assessed",
            note=f"{cov:.0%} of {n_cov} held-out values inside nominal {level:.0%} intervals"
            + ("; intervals look too narrow." if n_cov >= 20 and cov < level - 0.15 else "."),
        ),
    ]
    beat = best.model_id == base.model_id or (best.test[0].value or 0) < (base.test[0].value or 0)
    interp = [
        f"Frequency {s.freq}; {n} periods; season length {m or 'none'}; horizon {h}.",
        f"Selected '{best.title}' by the lowest rolling-origin backtest MAE ({best.test[0].value:.4g}) over {len(origins)} origins; baseline '{base.title}' MAE {base.test[0].value:.4g}.",
        "Backtest errors are held-out: every forecast was made from data before its origin. In-sample fitted values are shown separately and are not evidence of forecast accuracy.",
        f"Prediction intervals ({level:.0%}, {final.interval_method}) assume the model is correct; they omit parameter and model-selection uncertainty.",
    ]
    if best.model_id == base.model_id:
        interp.append(
            "No model beat the seasonal/naive baseline in the backtest; the baseline is the recommended forecast."
        )
    warn = (
        []
        if beat
        else [
            Notice(
                code="no_improvement_over_baseline",
                message="The selected model did not beat the baseline.",
            )
        ]
    )
    result = ModelResult(
        task="forecast",
        target=cfg.value_column,
        sample=SampleAccounting(
            n_rows=s.n_rows,
            n_used=n,
            exclusions=s.exclusions,
            missing_policy="Rows with a missing time or value are excluded; gaps refused unless declared zero.",
        ),
        preprocessing=[
            f"One value per {s.freq}"
            + (f" ({cfg.aggregation} of rows per period)" if cfg.aggregation != "none" else "")
            + "; timezone-aware timestamps on the UTC timeline."
        ],
        candidates=candidates,
        selection_rule="Lowest rolling-origin backtest MAE",
        selected_model=best.model_id,
        primary_metric="mae",
        checks=checks,
        tables=[
            ResultTable(
                name="forecast",
                columns=["period", "mean", "lower", "upper"],
                rows=[
                    [lab(t), float(a), float(b), float(c)]
                    for t, a, b, c in zip(future, mean, lo, hi, strict=True)
                ],
                note=f"Model '{best.title}' refitted on all {n} periods; {level:.0%} prediction intervals.",
            ),
            ResultTable(
                name="backtest_mae_by_step",
                columns=["step", *(c.model_id for c in ok)],
                rows=horizon_rows,
                note="Mean absolute held-out error at each forecast step across origins.",
            ),
        ],
        charts=charts,
        interpretation=interp,
        model_card=ModelCard(
            name=cfg.name or f"Forecast of {cfg.value_column}",
            purpose=cfg.purpose,
            task="forecast",
            target=cfg.value_column,
            features=[cfg.time_column],
            training_data={
                "n_rows": s.n_rows,
                "periods": n,
                "frequency": s.freq,
                "first": lab(s.times[0]),
                "last": lab(s.times[-1]),
                "filled_periods": s.filled,
            },
            evaluation={
                "backtest_origins": len(origins),
                "horizon": h,
                "mae": best.test[0].value,
                "rmse": best.test[1].value,
                "interval_coverage": cov,
            },
            selected_model=best.title,
            baseline={"model": base.title, "mae": base.test[0].value},
            limitations=[
                "Univariate: ignores drivers, promotions, holidays and structural breaks unless they are visible in the history.",
                "Accuracy beyond the backtested horizon is unknown.",
                "The last period may be incomplete if the data were extracted mid-period.",
            ],
            out_of_scope=["Scenario or causal questions (what if we change X)."],
            environment={},
        ),
    )
    bundle = {
        "task": "forecast",
        "model_id": best.model_id,
        "state": final.state,
        "horizon": h,
        "interval_level": level,
        "frequency": s.freq,
        "season_length": m,
        "last_period": lab(s.times[-1]),
        "forecast_mean": [float(v) for v in mean],
        "features": [],
        "target": cfg.value_column,
    }
    return TrainOutput(result, bundle, predictions, warn, s.n_rows, n, None)


def _params(mid: str, m: int | None, cfg: ForecastConfig) -> dict[str, Any]:
    if mid == "naive":
        return {}
    if mid == "seasonal_naive":
        return {"season_length": m}
    if mid == "ets":
        return {
            "error": "add",
            "trend": cfg.ets.trend,
            "damped": cfg.ets.damped,
            "seasonal": cfg.ets.seasonal if m else "none",
            "season_length": m,
        }
    return {"order": list(cfg.arima.order), "seasonal_order": [*cfg.arima.seasonal_order, m or 0]}
