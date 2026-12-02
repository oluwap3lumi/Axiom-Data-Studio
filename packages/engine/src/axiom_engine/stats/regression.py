"""Linear (OLS) and logistic regression with explicit design matrices and diagnostics.

Design: numeric predictors (optionally raw polynomial terms up to degree 10) and
categorical predictors (treatment/dummy coding against an explicit or first-sorted
reference level). Rows with any missing value in the model are excluded (listwise) and
counted. Rank-deficient designs are refused with the aliased terms named, never solved
silently. Coefficients describe associations conditional on the other predictors; they are
not causal effects. Fit statistics are in-sample.
"""

from __future__ import annotations

import math
import warnings
from dataclasses import dataclass
from typing import Any, Literal

import numpy as np
from pydantic import Field, JsonValue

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
    TestStatistic,
    VariableRef,
    VariableRole,
)
from axiom_engine.errors import EngineError
from axiom_engine.execution.context import ExecutionContext
from axiom_engine.stats.core import (
    Frame,
    StatMethod,
    StrictConfig,
    as_json_scalar,
    column_schema,
    finite_or_none,
    load_frame,
    scale_of,
)
from axiom_engine.stats.inference import NUMERIC_SCALES, _normality, _p_text, _require_outcome

MAX_PREDICTORS = 50
MAX_TERMS = 200
MAX_LEVELS = 50
INFLUENCE_MAX_N = 200_000
PLOT_POINTS = 2000
STATSMODELS = Reference(
    citation="Seabold, S. & Perktold, J. (2010). statsmodels: Econometric and statistical modeling with Python. Proc. 9th Python in Science Conference.",
    url="https://www.statsmodels.org/",
)
NIST_LLS = Reference(
    citation="NIST Statistical Reference Datasets: linear least squares regression.",
    url="https://www.itl.nist.gov/div898/strd/lls/lls.shtml",
)
CATEGORICAL_TYPES = frozenset({LogicalType.STRING, LogicalType.BOOLEAN, LogicalType.DATE})
ASSOCIATIONAL = "Coefficients describe associations conditional on the other predictors in this data; they are not causal effects unless the design supports that (e.g. randomisation)."


class Predictor(StrictConfig):
    column: str
    kind: Literal["numeric", "categorical"] | None = Field(
        None, description="Default: numeric for numeric columns, categorical otherwise"
    )
    degree: int = Field(1, ge=1, le=10, description="Raw polynomial degree (numeric only)")
    reference: JsonValue | None = Field(
        None, description="Reference level (categorical); default: first sorted level"
    )
    scale: MeasurementScale | None = None


class _RegressionConfig(StrictConfig):
    predictors: list[Predictor] = Field(min_length=1, max_length=MAX_PREDICTORS)
    intercept: bool = True
    alpha: float = Field(0.05, gt=0, lt=0.5)
    ci_level: float = Field(0.95, gt=0.5, lt=1)


def _kind(schema: DatasetSchema, p: Predictor) -> str:
    col = column_schema(schema, p.column)
    if p.kind:
        if p.kind == "numeric" and col.logical_type not in NUMERIC_TYPES:
            raise EngineError(
                "invalid_variable", f"'{p.column}' is not numeric.", {"column": p.column}
            )
        return p.kind
    if col.logical_type in NUMERIC_TYPES:
        scale = scale_of(col, p.scale)
        return (
            "categorical"
            if scale
            in (MeasurementScale.NOMINAL, MeasurementScale.ORDINAL, MeasurementScale.BINARY)
            else "numeric"
        )
    if col.logical_type in CATEGORICAL_TYPES or col.logical_type is LogicalType.INTEGER:
        return "categorical"
    raise EngineError(
        "invalid_variable",
        f"'{p.column}' ({col.logical_type.value}) cannot be used as a predictor.",
        {"column": p.column},
    )


def _validate_predictors(schema: DatasetSchema, config: _RegressionConfig, outcome: str) -> None:
    seen = set()
    for p in config.predictors:
        if p.column == outcome:
            raise EngineError(
                "invalid_config", f"'{outcome}' is the outcome and cannot also be a predictor."
            )
        if p.column in seen:
            raise EngineError("invalid_config", f"Predictor '{p.column}' is listed twice.")
        seen.add(p.column)
        if _kind(schema, p) == "categorical" and p.degree != 1:
            raise EngineError(
                "invalid_config",
                f"Polynomial degree applies to numeric predictors only ('{p.column}').",
            )


@dataclass
class Design:
    X: Any
    y: Any
    terms: list[str]
    rows: Any  # row indices (0-based) in the snapshot
    exclusions: list[Exclusion]
    levels: dict[str, tuple[Any, list[Any]]]  # categorical: (reference, other levels)


def _design(
    frame: Frame,
    schema: DatasetSchema,
    config: _RegressionConfig,
    outcome: str,
    y_values: Any | None = None,
) -> Design:
    names = [outcome] + [p.column for p in config.predictors]
    ok = np.ones(frame.n_rows, dtype=bool)
    excl: list[Exclusion] = []
    for n in names:
        c = frame[n]
        bad = ~c.valid & ok
        if int(np.sum(bad)):
            excl.append(
                Exclusion(reason=f"'{n}' is missing (NULL/non-finite)", count=int(np.sum(bad)))
            )
        ok &= c.valid
    cols: list[Any] = []
    terms: list[str] = []
    levels: dict[str, tuple[Any, list[Any]]] = {}
    if config.intercept:
        cols.append(np.ones(int(np.sum(ok))))
        terms.append("(Intercept)")
    for p in config.predictors:
        c = frame[p.column]
        if _kind(schema, p) == "numeric":
            x = np.asarray(c.values[ok], dtype=np.float64)
            for d in range(1, p.degree + 1):
                cols.append(x**d)
                terms.append(p.column if d == 1 else f"{p.column}^{d}")
        else:
            keys = np.array([as_json_scalar(v) for v in c.values[ok]], dtype=object)
            uniq = sorted(set(keys), key=lambda v: (str(type(v)), v))
            if len(uniq) > MAX_LEVELS:
                raise EngineError(
                    "too_many_levels",
                    f"'{p.column}' has {len(uniq)} levels (max {MAX_LEVELS}).",
                    {"column": p.column},
                )
            ref = p.reference if p.reference is not None else (uniq[0] if uniq else None)
            if ref not in uniq:
                raise EngineError(
                    "unknown_level",
                    f"Reference level {ref!r} not found in '{p.column}'.",
                    {"column": p.column},
                )
            others = [u for u in uniq if u != ref]
            levels[p.column] = (ref, others)
            for lev in others:
                cols.append((keys == lev).astype(np.float64))
                terms.append(f"{p.column}[{lev}]")
    if len(terms) > MAX_TERMS:
        raise EngineError("too_many_terms", f"{len(terms)} model terms exceed {MAX_TERMS}.")
    X = np.column_stack(cols) if cols else np.empty((int(np.sum(ok)), 0))
    y = (y_values if y_values is not None else frame[outcome].values)[ok]
    return Design(
        X=X,
        y=np.asarray(y, dtype=np.float64),
        terms=terms,
        rows=np.nonzero(ok)[0],
        exclusions=excl,
        levels=levels,
    )


def _check_rank(d: Design) -> None:
    n, p = d.X.shape
    if n <= p:
        raise EngineError(
            "too_few_observations",
            f"{n} complete rows for {p} model terms; more observations than terms are needed.",
        )
    # Scale columns to unit norm before the rank test so units do not matter.
    norms = np.linalg.norm(d.X, axis=0)
    if np.any(norms == 0):
        zero = [t for t, nrm in zip(d.terms, norms, strict=True) if nrm == 0]
        raise EngineError(
            "rank_deficient", f"Terms with no variation in the analysed rows: {', '.join(zero)}."
        )
    # Rank from the p×p R factor of the unit-scaled design: X = QR with orthonormal Q, so
    # R has the same singular values (and the same rank for any column subset) — one
    # O(n·p²) QR instead of n×p SVDs.
    R = _r_factor(d.X / norms)
    if np.linalg.matrix_rank(R) < p:
        aliased: list[str] = []
        kept: list[int] = []
        for j in range(p):
            trial = R[:, [*kept, j]]
            if np.linalg.matrix_rank(trial) > len(kept):
                kept.append(j)
            else:
                aliased.append(d.terms[j])
        raise EngineError(
            "rank_deficient",
            f"The design is rank deficient: {', '.join(aliased)} can be written as a combination of other terms (perfect collinearity). Remove or combine them.",
        )


def _r_factor(X: Any) -> Any:
    return np.linalg.qr(X, mode="r")


def _vif(d: Design) -> list[list[Any]]:
    """VIF_j = 1/(1 − R²_j) = [C⁻¹]_jj with C the correlation matrix of the non-intercept
    terms (regressions on the other terms *with* a constant, as statsmodels' VIF with an
    added constant). One pass over the data instead of one regression per term."""
    idx = [j for j, t in enumerate(d.terms) if t != "(Intercept)"]
    if not idx:
        return []
    Z = d.X[:, idx]
    Zc = Z - Z.mean(axis=0)
    nrm = np.sqrt(np.einsum("ij,ij->j", Zc, Zc))
    keep = nrm > 0
    vif: dict[int, float | None] = {}
    if np.any(keep):
        U = Zc[:, keep] / nrm[keep]
        C = U.T @ U
        try:
            diag = np.diag(np.linalg.inv(C))
        except np.linalg.LinAlgError:
            diag = np.full(int(np.sum(keep)), np.inf)
        for k, j in enumerate(np.nonzero(keep)[0]):
            vif[int(j)] = finite_or_none(float(diag[k]))
    return [[d.terms[j], vif.get(pos)] for pos, j in enumerate(idx)]


def _collinearity_check(vif: list[list[Any]], d: Design) -> AssumptionCheck:
    finite = [v for _, v in vif if v is not None]
    worst = max(finite) if finite else None
    poly = any("^" in t for t in d.terms)
    note = f"Largest VIF {worst:.3g}." if worst is not None else "VIF not available."
    bad = worst is not None and worst > 10
    if bad:
        note += " VIF > 10 indicates strong collinearity: coefficients and their SEs are unstable and hard to interpret individually."
        if poly:
            note += " (Polynomial terms: VIFs are computed on centred terms; high values are still expected — interpret the fitted curve rather than single coefficients.)"
    return AssumptionCheck(
        assumption_id="no_multicollinearity",
        method="variance inflation factors",
        statistic=worst,
        finding="evidence_against" if bad else "no_evidence_against",
        note=note,
    )


def _coef_table(
    terms: list[str], est: Any, se: Any, *, stat: Any, pvals: Any, ci: Any, stat_name: str
) -> ResultTable:
    rows = [
        [
            t,
            float(b),
            finite_or_none(e),
            finite_or_none(z),
            finite_or_none(pv),
            finite_or_none(lo),
            finite_or_none(hi),
        ]
        for t, b, e, z, pv, (lo, hi) in zip(terms, est, se, stat, pvals, ci, strict=True)
    ]
    return ResultTable(
        name="coefficients",
        columns=["term", "estimate", "se", stat_name, "p", "ci_low", "ci_high"],
        rows=rows,
    )


@dataclass
class _Basis:
    """Estimation basis for numeric terms: z = (x − c)/s (c = midrange, s = power of two),
    which is well conditioned; coefficients are mapped back to the raw basis exactly."""

    Z: Any
    groups: list[tuple[list[int], float, float]]  # (columns of x¹..xᵏ, c, s)


def _estimation_basis(d: Design, config: _RegressionConfig, schema: DatasetSchema) -> _Basis | None:
    if "(Intercept)" not in d.terms:
        return None  # centring changes the column space of a no-intercept model
    groups = []
    Z = d.X.copy()
    for pred in config.predictors:
        if _kind(schema, pred) != "numeric":
            continue
        j = d.terms.index(pred.column)
        idx = list(range(j, j + pred.degree))
        x = d.X[:, j]
        lo, hi = float(np.min(x)), float(np.max(x))
        c = (lo + hi) / 2
        half = (hi - lo) / 2
        sc = 2.0 ** round(math.log2(half)) if half > 0 else 1.0
        z = (x - c) / sc
        for k, col in enumerate(idx, start=1):
            Z[:, col] = z**k
        groups.append((idx, c, sc))
    return _Basis(Z, groups) if groups else None


def _to_raw(a: Any, cov: Any, basis: _Basis) -> tuple[Any, Any]:
    """Raw-basis coefficients and SEs from estimation-basis ones. Only the intercept and the
    polynomial columns change; their block is transformed in exact rational arithmetic
    (floats convert exactly), avoiding the cancellation that ruins raw-basis fits."""
    from fractions import Fraction  # noqa: PLC0415
    from math import comb  # noqa: PLC0415

    b = np.array(a, dtype=np.float64)
    se = np.sqrt(np.clip(np.diag(cov), 0, None))
    involved = [0] + [i for idx, _, _ in basis.groups for i in idx]
    pos = {col: k for k, col in enumerate(involved)}
    m = len(involved)
    exact = m <= 41
    num: Any = Fraction if exact else float
    T = [[num(0)] * m for _ in range(m)]
    T[0][0] = num(1)
    for idx, c, sc in basis.groups:
        cf, sf = num(c), num(sc)
        for k in range(1, len(idx) + 1):
            src = pos[idx[k - 1]]
            for j in range(k + 1):
                dst = 0 if j == 0 else pos[idx[j - 1]]
                T[dst][src] += comb(k, j) * (-cf) ** (k - j) / sf**k
    av = [num(float(a[col])) for col in involved]
    cv = [[num(float(cov[r][q])) for q in involved] for r in involved]
    for i, col in enumerate(involved):
        b[col] = float(sum(T[i][k] * av[k] for k in range(m)))
        var = sum(T[i][k] * sum(cv[k][q] * T[i][q] for q in range(m)) for k in range(m))
        se[col] = math.sqrt(max(float(var), 0.0))
    return b, se


def _inference(b: Any, se: Any, df: float, use_t: bool, level: float) -> tuple[Any, Any, Any]:
    from scipy import stats  # noqa: PLC0415

    with np.errstate(divide="ignore", invalid="ignore"):
        stat = b / se
    dist = stats.t(df) if use_t else stats.norm
    pvals = 2 * dist.sf(np.abs(stat))
    q = float(dist.ppf(1 - (1 - level) / 2))
    ci = np.column_stack([b - q * se, b + q * se])
    return stat, pvals, ci


def _plot_index(n: int) -> Any:
    return np.arange(n) if n <= PLOT_POINTS else np.linspace(0, n - 1, PLOT_POINTS).astype(int)


# --- linear regression -------------------------------------------------------------------
class LinearConfig(_RegressionConfig):
    outcome: VariableRef
    robust: Literal["none", "HC3"] = Field(
        "none", description="HC3 heteroscedasticity-consistent standard errors"
    )


class LinearRegressionMethod(StatMethod):
    id = "reg.linear"
    family = "inferential"
    title = "Linear regression (OLS)"
    purpose = "Models a numeric outcome as a linear function of predictors; reports coefficients with intervals, fit and diagnostics."
    roles = (
        VariableRole(name="outcome", description="Numeric outcome", scales=list(NUMERIC_SCALES)),
        VariableRole(
            name="predictors",
            description="Numeric (optionally polynomial) and categorical predictors",
            scales=list(MeasurementScale),
            max_count=MAX_PREDICTORS,
        ),
    )
    config_model = LinearConfig
    assumptions = (
        Assumption(
            id="linearity",
            statement="The mean of the outcome is linear in the model terms.",
            assessable=False,
            diagnostic="Residuals-vs-fitted plot",
        ),
        Assumption(
            id="independence",
            statement="Errors are independent (no clustering or serial correlation).",
            assessable=False,
            diagnostic="Durbin–Watson (meaningful only if rows are in time order)",
        ),
        Assumption(
            id="homoscedasticity",
            statement="Errors have constant variance (classic SEs).",
            assessable=True,
            diagnostic="Breusch–Pagan; use HC3 SEs if violated",
        ),
        Assumption(
            id="normality",
            statement="Errors are approximately normal (for small-sample inference).",
            assessable=True,
            diagnostic="Jarque–Bera / Shapiro–Wilk on residuals",
        ),
        Assumption(
            id="no_multicollinearity",
            statement="Predictors are not strongly collinear.",
            assessable=True,
            diagnostic="VIF, condition number",
        ),
    )
    sample_requirements = "More complete rows than model terms; a full-rank design."
    missing_policy = "Listwise: rows with a missing value in the outcome or any predictor are excluded and counted."
    computation = "statsmodels OLS (QR decomposition); influence diagnostics for n ≤ 200,000."
    outputs = (
        "coefficients (estimate, SE, t, p, CI), R², adjusted R², F test, residual SE, AIC/BIC, VIF, Breusch–Pagan, residual normality, Cook's distance, leverage, Durbin–Watson",
    )
    interpretation_rules = (
        ASSOCIATIONAL,
        "R² is in-sample explained variance, not predictive accuracy.",
        "Without an intercept R² is uncentred and not comparable to models with an intercept.",
    )
    limitations = (
        "No interactions or splines yet (polynomial terms only).",
        "Influential points are flagged, never removed.",
    )
    references = (
        STATSMODELS,
        NIST_LLS,
        Reference(
            citation="Long, J. S. & Ervin, L. H. (2000). Using heteroscedasticity consistent standard errors in the linear regression model. The American Statistician 54, 217–224."
        ),
    )

    def validate(self, schema: DatasetSchema, config: LinearConfig) -> list[Notice]:
        _require_outcome(schema, config.outcome, NUMERIC_SCALES)
        _validate_predictors(schema, config, config.outcome.column)
        return []

    def execute(
        self, path: Any, schema: DatasetSchema, config: LinearConfig, ctx: ExecutionContext
    ) -> StatisticalResult:
        numeric = [config.outcome.column] + [
            p.column for p in config.predictors if _kind(schema, p) == "numeric"
        ]
        native = [p.column for p in config.predictors if _kind(schema, p) == "categorical"]
        frame = load_frame(path, schema, numeric, ctx, native=native)
        return self._fit(frame, schema, config, ctx)

    def _fit(
        self, frame: Frame, schema: DatasetSchema, config: LinearConfig, ctx: ExecutionContext
    ) -> StatisticalResult:
        from statsmodels.regression.linear_model import OLS  # noqa: PLC0415
        from statsmodels.stats.diagnostic import het_breuschpagan  # noqa: PLC0415
        from statsmodels.stats.stattools import durbin_watson, jarque_bera  # noqa: PLC0415

        y_name = config.outcome.column
        d = _design(frame, schema, config, y_name)
        basis = _estimation_basis(d, config, schema)
        Xe = basis.Z if basis else d.X
        _check_rank(Design(Xe, d.y, d.terms, d.rows, d.exclusions, d.levels))
        ctx.check_cancelled()
        model = OLS(d.y, Xe)
        res = model.fit(method="qr", cov_type="HC3" if config.robust == "HC3" else "nonrobust")
        n, p = d.X.shape
        if basis:
            est, se = _to_raw(res.params, res.cov_params(), basis)
        else:
            est, se = np.asarray(res.params), np.asarray(res.bse)
        stat, pvals, ci = _inference(est, se, float(res.df_resid), bool(res.use_t), config.ci_level)
        table = _coef_table(d.terms, est, se, stat=stat, pvals=pvals, ci=ci, stat_name="t")
        table.note = (
            (
                "HC3 robust standard errors."
                if config.robust == "HC3"
                else "Classic OLS standard errors."
            )
            + f" {int(config.ci_level * 100)}% intervals."
            + (
                " Polynomial terms were estimated in a centred, scaled basis for numerical accuracy and are reported on the original scale."
                if basis
                else ""
            )
        )
        resid = res.resid
        fitted = res.fittedvalues
        df_model = p - (1 if config.intercept else 0)
        f_stat = finite_or_none(res.fvalue) if df_model > 0 else None
        f_p = finite_or_none(res.f_pvalue) if df_model > 0 else None
        tests = [
            TestStatistic(
                name="F (all slopes = 0)" + (" robust Wald" if config.robust == "HC3" else ""),
                statistic=f_stat,
                df=float(df_model),
                df2=float(res.df_resid),
                p_value=f_p,
                undefined_reason=None if df_model > 0 else "no slope terms",
            )
        ]
        unit = frame[y_name].schema.unit
        fit_rows = [
            ["n", n],
            ["model terms", p],
            ["residual df", float(res.df_resid)],
            ["R²" + ("" if config.intercept else " (uncentred)"), float(res.rsquared)],
            ["adjusted R²" + ("" if config.intercept else " (uncentred)"), float(res.rsquared_adj)],
            ["residual standard error", math.sqrt(float(res.scale))],
            ["log-likelihood", float(res.llf)],
            ["AIC", float(res.aic)],
            ["BIC", float(res.bic)],
            ["Durbin–Watson", float(durbin_watson(resid))],
        ]
        checks: list[AssumptionCheck] = []
        jb, jb_p, _, _ = jarque_bera(resid)
        checks.append(
            AssumptionCheck(
                assumption_id="normality",
                method="Jarque–Bera on residuals",
                statistic=float(jb),
                p_value=float(jb_p),
                finding="evidence_against" if jb_p < 0.05 else "no_evidence_against",
                note=f"p = {float(jb_p):.3g}"
                + (
                    "; non-normal residuals matter mainly for small samples and prediction intervals."
                    if jb_p < 0.05
                    else "; no evidence against normal residuals."
                ),
            )
        )
        if n <= 5000:
            checks.append(_normality(resid, "residuals"))
        if df_model > 0:
            exog_bp = Xe if config.intercept else np.column_stack([np.ones(n), Xe])
            bp, bp_p, _, _ = het_breuschpagan(resid, exog_bp)
            checks.append(
                AssumptionCheck(
                    assumption_id="homoscedasticity",
                    method="Breusch–Pagan",
                    statistic=float(bp),
                    p_value=float(bp_p),
                    finding="evidence_against" if bp_p < 0.05 else "no_evidence_against",
                    note=f"p = {float(bp_p):.3g}"
                    + (
                        "; evidence of non-constant variance — consider HC3 robust SEs."
                        if bp_p < 0.05 and config.robust == "none"
                        else "."
                    ),
                )
            )
        # VIFs on the estimation basis: identical to raw VIFs for linear terms; for polynomial
        # terms the centred version is the meaningful (and numerically stable) one.
        vif = _vif(Design(Xe, d.y, d.terms, d.rows, d.exclusions, d.levels)) if df_model > 0 else []
        if vif:
            checks.append(_collinearity_check(vif, d))
        cond = float(np.linalg.cond(_r_factor(d.X / np.linalg.norm(d.X, axis=0))))
        fit_rows.append(["condition number (unit-scaled X)", cond])
        tables = [
            table,
            ResultTable(
                name="fit",
                columns=["statistic", "value"],
                rows=fit_rows,
                note="In-sample fit statistics.",
            ),
        ]
        if vif:
            tables.append(ResultTable(name="vif", columns=["term", "VIF"], rows=vif))
        if n <= INFLUENCE_MAX_N:
            infl = res.get_influence()
            cooks = infl.cooks_distance[0]
            lev = infl.hat_matrix_diag
            thr_c, thr_h = 4 / n, 2 * p / n
            top = np.argsort(-cooks)[:10]
            tables.append(
                ResultTable(
                    name="influence",
                    columns=["row_number", "cooks_distance", "leverage", "residual"],
                    rows=[
                        [int(d.rows[i]) + 1, float(cooks[i]), float(lev[i]), float(resid[i])]
                        for i in top
                    ],
                    note=f"Top 10 by Cook's distance. {int(np.sum(cooks > thr_c))} rows exceed 4/n = {thr_c:.3g}; {int(np.sum(lev > thr_h))} exceed leverage 2p/n = {thr_h:.3g}. Flagged rows are not removed.",
                )
            )
        idx = _plot_index(n)
        ctx.check_cancelled()
        interp = [
            _p_text(f_p, config.alpha, "all slope coefficients are 0")
            if df_model > 0
            else "Intercept-only model."
        ]
        interp.append(
            f"R² = {res.rsquared:.4f} (in-sample{', uncentred' if not config.intercept else ''})."
        )
        interp.append(ASSOCIATIONAL)
        return StatisticalResult(
            analysis_kind=self.id,
            variables={"outcome": [y_name], "predictors": [pp.column for pp in config.predictors]},
            sample=SampleAccounting(
                n_rows=frame.n_rows,
                n_used=n,
                exclusions=d.exclusions,
                missing_policy=self.missing_policy,
            ),
            alpha=config.alpha,
            tests=tests,
            estimates=[
                Estimate(
                    name=t,
                    value=float(b),
                    se=finite_or_none(s),
                    ci_low=finite_or_none(lo),
                    ci_high=finite_or_none(hi),
                    ci_level=config.ci_level,
                    ci_method="t" + (" (HC3)" if config.robust == "HC3" else ""),
                    unit=unit if t == "(Intercept)" else None,
                )
                for t, b, s, (lo, hi) in zip(d.terms, est, se, ci, strict=True)
            ][:MAX_TERMS],
            tables=tables,
            assumption_checks=checks,
            interpretation=interp,
            charts={
                "residuals_vs_fitted": {
                    "fitted": [float(v) for v in fitted[idx]],
                    "residuals": [float(v) for v in resid[idx]],
                    "sampled": n > PLOT_POINTS,
                },
                "levels": {k: {"reference": v[0], "levels": v[1]} for k, v in d.levels.items()},
            },
        )


# --- logistic regression ------------------------------------------------------------------
class LogisticConfig(_RegressionConfig):
    outcome: str
    event: JsonValue | None = Field(
        None, description="Outcome value counted as the event (required unless boolean or 0/1)"
    )


class LogisticRegressionMethod(StatMethod):
    id = "reg.logistic"
    family = "inferential"
    title = "Logistic regression (binary outcome)"
    purpose = "Models the log-odds of a binary event as a linear function of predictors; reports odds ratios with intervals."
    roles = (
        VariableRole(
            name="outcome",
            description="Binary outcome with an explicit event value",
            scales=[MeasurementScale.BINARY, MeasurementScale.NOMINAL],
        ),
        VariableRole(
            name="predictors",
            description="Numeric and categorical predictors",
            scales=list(MeasurementScale),
            max_count=MAX_PREDICTORS,
        ),
    )
    config_model = LogisticConfig
    assumptions = (
        Assumption(id="independence", statement="Observations are independent.", assessable=False),
        Assumption(
            id="linearity_logit",
            statement="Numeric predictors are linear in the log-odds.",
            assessable=False,
        ),
        Assumption(
            id="events_per_variable",
            statement="Enough events per model term (rule of thumb ≥ 10) for stable estimates.",
            assessable=True,
            diagnostic="events per term",
        ),
        Assumption(
            id="no_separation",
            statement="No predictor combination perfectly separates events from non-events.",
            assessable=True,
            diagnostic="Convergence and fitted-probability checks",
        ),
        Assumption(
            id="no_multicollinearity",
            statement="Predictors are not strongly collinear.",
            assessable=True,
            diagnostic="VIF",
        ),
    )
    sample_requirements = "Both outcome classes present; more rows than terms; no separation."
    missing_policy = "Listwise: rows with a missing outcome or predictor are excluded and counted."
    computation = "statsmodels Logit (Newton–Raphson, max 100 iterations); Wald intervals."
    outputs = (
        "coefficients (log-odds) and odds ratios with Wald CIs, z, p, LR test vs null, McFadden pseudo-R², AIC/BIC, events per term, VIF",
    )
    interpretation_rules = (
        ASSOCIATIONAL,
        "Odds ratios are not risk ratios unless the event is rare.",
        "In-sample fit statistics are not predictive performance (see predictive analysis, P4).",
    )
    limitations = (
        "Wald intervals; profile-likelihood intervals are scheduled.",
        "Separation is refused rather than handled by penalised (Firth) estimation.",
    )
    references = (
        STATSMODELS,
        Reference(
            citation="Hosmer, D. W., Lemeshow, S. & Sturdivant, R. X. (2013). Applied Logistic Regression (3rd ed.). Wiley."
        ),
    )

    def validate(self, schema: DatasetSchema, config: LogisticConfig) -> list[Notice]:
        col = column_schema(schema, config.outcome)
        if col.logical_type in {LogicalType.FLOAT, LogicalType.DECIMAL}:
            raise EngineError(
                "invalid_variable",
                f"'{config.outcome}' is continuous; logistic regression needs a binary outcome.",
                {"column": config.outcome},
            )
        if config.event is None and col.logical_type not in {
            LogicalType.BOOLEAN,
            LogicalType.INTEGER,
        }:
            raise EngineError(
                "invalid_config",
                f"Choose which value of '{config.outcome}' is the event ('event').",
            )
        _validate_predictors(schema, config, config.outcome)
        return []

    def execute(
        self, path: Any, schema: DatasetSchema, config: LogisticConfig, ctx: ExecutionContext
    ) -> StatisticalResult:
        numeric = [p.column for p in config.predictors if _kind(schema, p) == "numeric"]
        native = [config.outcome] + [
            p.column for p in config.predictors if _kind(schema, p) == "categorical"
        ]
        frame = load_frame(path, schema, numeric, ctx, native=native)
        return self._fit(frame, schema, config, ctx)

    def _fit(
        self, frame: Frame, schema: DatasetSchema, config: LogisticConfig, ctx: ExecutionContext
    ) -> StatisticalResult:
        from statsmodels.discrete.discrete_model import Logit  # noqa: PLC0415
        from statsmodels.tools.sm_exceptions import ConvergenceWarning, PerfectSeparationWarning  # noqa: PLC0415

        out = frame[config.outcome]
        raw = np.array([as_json_scalar(v) for v in out.values], dtype=object)
        observed = sorted({v for v in raw[out.valid]}, key=lambda v: (str(type(v)), str(v)))
        if config.event is not None:
            event = config.event
            if event not in observed:
                raise EngineError(
                    "unknown_level", f"Event value {event!r} not found in '{config.outcome}'."
                )
        else:
            if set(observed) - {0, 1}:
                raise EngineError(
                    "invalid_config",
                    f"'{config.outcome}' has values other than 0/1; choose the event value.",
                )
            event = True if any(isinstance(v, bool) for v in observed) else 1
        if len(observed) > 2 and config.event is not None:
            others = [v for v in observed if v != event]
            note_other = f"Non-event = all other values ({', '.join(str(v) for v in others[:5])}{'…' if len(others) > 5 else ''})."
        else:
            note_other = ""
        y_all = np.array([1.0 if v == event else 0.0 for v in raw])
        d = _design(frame, schema, config, config.outcome, y_values=y_all)
        n, p = d.X.shape
        events = int(d.y.sum())
        if events in (0, n):
            raise EngineError(
                "single_class",
                "All analysed rows are in one outcome class; the model is not estimable.",
            )
        _check_rank(d)
        ctx.check_cancelled()
        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always")
            try:
                res = Logit(d.y, d.X).fit(disp=0, maxiter=100, method="newton")
            except np.linalg.LinAlgError as exc:
                raise EngineError(
                    "not_estimable", f"The model could not be estimated: {exc}."
                ) from exc
        sep = any(issubclass(w.category, PerfectSeparationWarning) for w in caught)
        prob = res.predict(d.X)
        if sep or float(np.max(np.abs(d.y - prob))) < 1e-6:
            raise EngineError(
                "separation",
                "Perfect or quasi-perfect separation: some predictor values predict the outcome exactly, so maximum-likelihood estimates do not exist (they diverge). Remove or combine the separating predictor, or collect more data.",
            )
        converged = bool(res.mle_retvals.get("converged", False))
        if not converged or any(issubclass(w.category, ConvergenceWarning) for w in caught):
            raise EngineError(
                "not_converged",
                "The fit did not converge in 100 iterations; estimates are not reported.",
            )
        ci = res.conf_int(alpha=1 - config.ci_level)
        table = _coef_table(
            d.terms, res.params, res.bse, stat=res.tvalues, pvals=res.pvalues, ci=ci, stat_name="z"
        )
        table.note = f"Log-odds scale; Wald {int(config.ci_level * 100)}% intervals."
        or_rows = [
            [t, math.exp(float(b)), math.exp(float(lo)), math.exp(float(hi))]
            for t, b, (lo, hi) in zip(d.terms, res.params, ci, strict=True)
            if t != "(Intercept)"
        ]
        lr, lr_p = float(res.llr), float(res.llr_pvalue)
        df_model = p - (1 if config.intercept else 0)
        epv = min(events, n - events) / max(df_model, 1)
        checks = [
            AssumptionCheck(
                assumption_id="events_per_variable",
                method="events per model term",
                statistic=epv,
                finding="evidence_against" if epv < 10 else "no_evidence_against",
                note=f"{min(events, n - events)} cases in the smaller class for {df_model} terms (EPV {epv:.1f})"
                + (
                    "; estimates may be unstable or biased (consider fewer terms)."
                    if epv < 10
                    else "."
                ),
            ),
            AssumptionCheck(
                assumption_id="no_separation",
                method="fitted probabilities and convergence",
                finding="no_evidence_against",
                note=f"Converged in {res.mle_retvals.get('iterations')} iterations; no separation detected.",
            ),
        ]
        vif = _vif(d) if df_model > 0 else []
        if vif:
            checks.append(_collinearity_check(vif, d))
        tables = [
            table,
            ResultTable(
                name="odds_ratios",
                columns=["term", "odds_ratio", "ci_low", "ci_high"],
                rows=or_rows,
                note="exp(coefficient); exp of the Wald interval.",
            ),
            ResultTable(
                name="fit",
                columns=["statistic", "value"],
                rows=[
                    ["n", n],
                    ["events", events],
                    ["model terms", p],
                    ["log-likelihood", float(res.llf)],
                    ["null log-likelihood", float(res.llnull)],
                    ["LR χ²", lr],
                    ["LR df", float(res.df_model)],
                    ["LR p", lr_p],
                    ["McFadden pseudo-R²", float(res.prsquared)],
                    ["AIC", float(res.aic)],
                    ["BIC", float(res.bic)],
                ],
                note="In-sample statistics.",
            ),
        ]
        if vif:
            tables.append(ResultTable(name="vif", columns=["term", "VIF"], rows=vif))
        return StatisticalResult(
            analysis_kind=self.id,
            variables={
                "outcome": [config.outcome],
                "predictors": [pp.column for pp in config.predictors],
            },
            sample=SampleAccounting(
                n_rows=frame.n_rows,
                n_used=n,
                exclusions=d.exclusions,
                missing_policy=self.missing_policy,
            ),
            alpha=config.alpha,
            tests=[
                TestStatistic(
                    name="likelihood-ratio χ² (vs intercept-only)",
                    statistic=lr,
                    df=float(res.df_model),
                    p_value=lr_p,
                )
            ],
            estimates=[
                Estimate(
                    name=f"OR {r[0]}",
                    value=r[1],
                    ci_low=r[2],
                    ci_high=r[3],
                    ci_level=config.ci_level,
                    ci_method="Wald (exponentiated)",
                )
                for r in or_rows
            ],
            tables=tables,
            assumption_checks=checks,
            interpretation=[
                f"Event: {config.outcome} = {event!r} ({events} of {n} rows). {note_other}".strip(),
                _p_text(lr_p, config.alpha, "all slope coefficients are 0"),
                ASSOCIATIONAL,
                "Odds ratios compare odds, not probabilities; they approximate risk ratios only for rare events.",
            ],
            charts={
                "levels": {k: {"reference": v[0], "levels": v[1]} for k, v in d.levels.items()}
            },
        )


__all__ = ["LinearRegressionMethod", "LogisticRegressionMethod"]
