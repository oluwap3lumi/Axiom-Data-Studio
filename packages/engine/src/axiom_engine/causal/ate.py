"""Average treatment effect by back-door adjustment (P5A).

Steps: user-authored DAG → explicit confirmation of the causal assumptions → back-door
identification (``graph.identify``) → if identified, estimation by
* ``regression``: linear outcome model with treatment × centred-covariate interactions
  (g-computation; the treatment coefficient is the ATE when the model is correct), HC3 SE;
* ``ipw``: inverse probability weighting with a logistic propensity model and normalised
  (Hájek) weights, seeded percentile bootstrap (propensity refitted per resample);
→ overlap and balance diagnostics → refutation checks (placebo treatment, random common
cause, data subsets), presented as robustness checks, never as proof.
Not identified ⇒ no estimate (``not_identified``).
"""

from __future__ import annotations

import math
from pathlib import Path
from typing import Any, Literal

import numpy as np
from pydantic import Field, model_validator

from axiom_engine.causal.graph import CausalGraph, Identification, identify
from axiom_engine.contracts.envelope import Notice, SemanticStatus
from axiom_engine.contracts.schema import NUMERIC_TYPES, DatasetSchema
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
    VariableRole,
)
from axiom_engine.errors import EngineError
from axiom_engine.execution.context import ExecutionContext
from axiom_engine.stats.core import (
    StatMethod,
    StrictConfig,
    column_schema,
    finite_or_none,
    load_frame,
    require_stats,
)

PEARL = Reference(
    citation="Pearl, J. (2009). Causality (2nd ed.), §3.3 (back-door criterion). Cambridge University Press."
)
HERNAN = Reference(
    citation="Hernán, M. A., & Robins, J. M. (2020). Causal Inference: What If. Chapman & Hall/CRC (ch. 12–13: IP weighting and standardisation).",
    url="https://miguelhernan.org/whatifbook",
)
STATEMENTS: dict[str, str] = {
    "dag_complete": "The graph contains every common cause of treatment and outcome (latent ones marked unobserved): no unmeasured confounding beyond what the graph shows.",
    "positivity": "Every unit could have received either treatment level given its adjustment covariates (overlap).",
    "consistency": "The treatment is well defined and one unit's treatment does not affect another unit's outcome (consistency; no interference).",
    "model_specification": "The estimation model is adequate: a linear outcome model with treatment–covariate interactions (regression) or a logistic propensity model (IPW) on the adjustment set.",
}
AssumptionId = Literal["dag_complete", "positivity", "consistency", "model_specification"]
SMD_LIMIT = 0.1


class CausalAteConfig(StrictConfig):
    graph: CausalGraph
    treatment: str = Field(min_length=1, max_length=128, description="Binary treatment column")
    treated_value: str = Field(min_length=1, max_length=200, description="Value meaning 'treated'")
    control_value: str = Field(min_length=1, max_length=200, description="Value meaning 'control'")
    outcome: str = Field(min_length=1, max_length=128)
    estimand: Literal["ATE"] = "ATE"
    method: Literal["regression", "ipw"] = "regression"
    adjustment: list[str] | None = Field(
        None,
        max_length=50,
        description="Explicit adjustment set (validated); empty = minimal valid set",
    )
    confirmed_assumptions: list[AssumptionId] = Field(
        default_factory=list, description="All causal assumptions must be confirmed explicitly"
    )
    trim: tuple[float, float] | None = Field(
        None,
        description="IPW only: keep units with propensity in [low, high] (changes the estimand)",
    )
    bootstrap: int = Field(500, ge=100, le=5000)
    refutations: bool = True
    seed: int = Field(42, ge=0, le=2**32 - 1)
    alpha: float = Field(0.05, gt=0, lt=0.5)

    @model_validator(mode="after")
    def _check(self) -> CausalAteConfig:
        if self.treated_value == self.control_value:
            raise ValueError("treated and control values must differ")
        if self.trim is not None:
            if self.method != "ipw":
                raise ValueError("trim applies to IPW only")
            lo, hi = self.trim
            if not 0 < lo < hi < 1:
                raise ValueError("trim must satisfy 0 < low < high < 1")
        return self


def _key(v: Any) -> str:
    if isinstance(v, bool):
        return "true" if v else "false"
    if isinstance(v, float) and v.is_integer():
        return str(int(v))
    if hasattr(v, "isoformat"):
        return str(v.isoformat())
    return str(v)


def _design(columns: dict[str, Any], n: int, numeric: set[str]) -> tuple[Any, list[str]]:
    """Numeric columns as-is; categorical columns one-hot with the first level dropped."""
    parts, names = [], []
    for c, values in columns.items():
        if c in numeric:
            parts.append(np.asarray(values, dtype=float).reshape(-1, 1))
            names.append(c)
        else:
            levels = sorted({_key(v) for v in values})
            keys = np.asarray([_key(v) for v in values], dtype=object)
            for lv in levels[1:]:
                parts.append((keys == lv).astype(float).reshape(-1, 1))
                names.append(f"{c}={lv}")
    if not parts:
        return np.zeros((n, 0)), []
    return np.hstack(parts).astype(float), names


def _ate_regression(t: Any, y: Any, Z: Any) -> tuple[float, float]:
    import statsmodels.api as sm  # noqa: PLC0415

    Zc = Z - Z.mean(axis=0) if Z.shape[1] else Z
    X = (
        np.column_stack([np.ones(len(t)), t, Zc, t[:, None] * Zc])
        if Z.shape[1]
        else np.column_stack([np.ones(len(t)), t])
    )
    if np.linalg.matrix_rank(X) < X.shape[1]:
        raise EngineError(
            "collinear_covariates",
            "The adjustment covariates are collinear (or constant within a treatment group); the outcome model is not estimable.",
        )
    res = sm.OLS(y, X).fit(cov_type="HC3")
    return float(res.params[1]), float(res.bse[1])


def _propensity(t: Any, Z: Any) -> Any:
    import warnings  # noqa: PLC0415

    import statsmodels.api as sm  # noqa: PLC0415

    if not Z.shape[1]:
        return np.full(len(t), t.mean())
    X = np.column_stack([np.ones(len(t)), Z])
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        try:
            res = sm.Logit(t, X).fit(disp=0, maxiter=200)
        except np.linalg.LinAlgError as exc:
            raise EngineError(
                "positivity_violation",
                "The propensity model could not be fitted (separation or collinearity): some covariate patterns occur in only one treatment group.",
            ) from exc
    return np.asarray(res.predict(X), dtype=float)


def _ipw(t: Any, y: Any, e: Any) -> float:
    w1, w0 = t / e, (1 - t) / (1 - e)
    return float(np.sum(w1 * y) / np.sum(w1) - np.sum(w0 * y) / np.sum(w0))


def _smd(x: Any, t: Any, w: Any | None = None) -> float | None:
    w = np.ones(len(t)) if w is None else w
    m1 = np.average(x[t == 1], weights=w[t == 1])
    m0 = np.average(x[t == 0], weights=w[t == 0])
    v1 = np.average((x[t == 1] - m1) ** 2, weights=w[t == 1])
    v0 = np.average((x[t == 0] - m0) ** 2, weights=w[t == 0])
    sd = math.sqrt((v1 + v0) / 2)
    return None if sd == 0 else float((m1 - m0) / sd)


class CausalAteMethod(StatMethod):
    id = "causal.ate"
    family = "causal"
    title = "Average treatment effect (back-door adjustment)"
    purpose = "Estimates the average causal effect of a binary treatment on an outcome under a user-authored causal graph, if the graph identifies it."
    roles = (
        VariableRole(
            name="treatment",
            description="Binary treatment",
            scales=[MeasurementScale.BINARY, MeasurementScale.NOMINAL],
        ),
        VariableRole(
            name="outcome",
            description="Outcome",
            scales=[MeasurementScale.INTERVAL, MeasurementScale.RATIO, MeasurementScale.BINARY],
        ),
        VariableRole(
            name="adjustment",
            description="Adjustment set (chosen by identification)",
            scales=list(MeasurementScale),
            min_count=0,
            max_count=None,
        ),
    )
    config_model = CausalAteConfig
    assumptions = tuple(
        Assumption(
            id=k,
            statement=v,
            assessable=k == "positivity",
            diagnostic="propensity overlap" if k == "positivity" else None,
        )
        for k, v in STATEMENTS.items()
    )
    sample_requirements = "Binary treatment with both groups present; enough units in each group for the adjustment covariates."
    missing_policy = (
        "Complete cases on treatment, outcome and the adjustment set (excluded rows counted)."
    )
    computation = "Identification by d-separation (networkx). Regression: OLS with HC3 SE. IPW: logistic propensity, Hájek weights, seeded percentile bootstrap. O(n·p²) per fit."
    outputs = (
        "identification",
        "ATE estimate with interval",
        "unadjusted difference",
        "overlap",
        "balance",
        "refutations",
    )
    interpretation_rules = (
        "The estimate is causal only under the stated graph and the confirmed assumptions.",
        "Refutation checks are robustness checks; passing them does not prove causation.",
        "If the effect is not identified, no estimate is produced.",
    )
    limitations = (
        "Only back-door adjustment is supported; front-door and instrumental-variable designs return not_identified.",
        "The graph is authored by the user and is not validated against the data; unmeasured confounding not represented in the graph biases the estimate.",
        "HC3 standard errors of the regression estimator treat covariate means as fixed.",
    )
    references = (PEARL, HERNAN)
    library = "networkx/statsmodels"

    def validate(self, schema: DatasetSchema, config: Any) -> list[Notice]:
        cfg: CausalAteConfig = config
        names = {c.name for c in schema.columns}
        missing = sorted(set(STATEMENTS) - set(cfg.confirmed_assumptions))
        if missing:
            raise EngineError(
                "assumptions_not_confirmed",
                "Confirm every causal assumption before estimating: "
                + "; ".join(f"{k}: {STATEMENTS[k]}" for k in missing),
                {"missing": missing},
            )
        for n in cfg.graph.nodes:
            if n.observed and n.name not in names:
                raise EngineError(
                    "invalid_graph",
                    f"Observed node '{n.name}' is not a dataset column; mark it unobserved (latent) or rename it.",
                    {"column": n.name},
                )
        out = column_schema(schema, cfg.outcome)
        if out.logical_type not in NUMERIC_TYPES and out.logical_type.value != "boolean":
            raise EngineError(
                "invalid_variable",
                f"The outcome '{cfg.outcome}' must be numeric.",
                {"column": cfg.outcome},
            )
        column_schema(schema, cfg.treatment)
        return []

    def execute(
        self, path: Path, schema: DatasetSchema, config: Any, ctx: ExecutionContext
    ) -> StatisticalResult:
        require_stats()
        cfg: CausalAteConfig = config
        ident = identify(cfg.graph, cfg.treatment, cfg.outcome, cfg.adjustment)
        ident_table = self._ident_table(ident)
        variables = {
            "treatment": [cfg.treatment],
            "outcome": [cfg.outcome],
            "adjustment": ident.adjustment_set or [],
        }
        if not ident.identified:
            frame = load_frame(path, schema, [], ctx, native=[cfg.treatment])
            return StatisticalResult(
                analysis_kind="causal_ate",
                variables=variables,
                sample=SampleAccounting(
                    n_rows=frame.n_rows, n_used=0, missing_policy=self.missing_policy
                ),
                estimates=[
                    Estimate(
                        name="ATE", value=None, undefined_reason="not identified: " + ident.reason
                    )
                ],
                tables=[ident_table],
                interpretation=[
                    ident.reason,
                    "No effect is estimated. Revise the graph only if you have substantive reasons — not to obtain an estimate.",
                ],
                semantic_status=SemanticStatus.NOT_IDENTIFIED,
            )
        Zs = ident.adjustment_set or []
        numeric = {c for c in Zs if column_schema(schema, c).logical_type in NUMERIC_TYPES}
        frame = load_frame(
            path,
            schema,
            [cfg.outcome, *sorted(numeric)],
            ctx,
            native=[cfg.treatment, *[c for c in Zs if c not in numeric]],
        )
        n = frame.n_rows
        tcol = frame[cfg.treatment]
        keys = np.asarray([None if v is None else _key(v) for v in tcol.values], dtype=object)
        other = sorted(
            {k for k in keys if k is not None and k not in {cfg.treated_value, cfg.control_value}}
        )
        if other:
            raise EngineError(
                "treatment_not_binary",
                f"The treatment has values other than '{cfg.treated_value}'/'{cfg.control_value}': {other[:5]}. Recode it explicitly first.",
                {"values": other[:5]},
            )
        valid = np.asarray([k is not None for k in keys]) & frame[cfg.outcome].valid
        for c in Zs:
            valid &= frame[c].valid
        excl = (
            [
                Exclusion(
                    reason="missing treatment, outcome or adjustment covariate",
                    count=int((~valid).sum()),
                )
            ]
            if (~valid).any()
            else []
        )
        t = (keys[valid] == cfg.treated_value).astype(float)
        y = frame[cfg.outcome].values[valid].astype(float)
        Z, znames = _design({c: frame[c].values[valid] for c in Zs}, len(t), numeric)
        n1, n0 = int(t.sum()), int(len(t) - t.sum())
        if min(n1, n0) < 2:
            raise EngineError(
                "treatment_group_too_small",
                f"Treated {n1}, control {n0}: both groups need at least 2 complete rows.",
            )
        ctx.check_cancelled()
        e = _propensity(t, Z)
        checks: list[AssumptionCheck] = []
        trimmed = 0
        if cfg.trim is not None:
            keep = (e >= cfg.trim[0]) & (e <= cfg.trim[1])
            trimmed = int((~keep).sum())
            t, y, Z, e = t[keep], y[keep], Z[keep], e[keep]
            excl.append(
                Exclusion(
                    reason=f"propensity outside [{cfg.trim[0]}, {cfg.trim[1]}] (trimmed; estimand = ATE in the overlap population)",
                    count=trimmed,
                )
            )
            if min(int(t.sum()), int(len(t) - t.sum())) < 2:
                raise EngineError(
                    "treatment_group_too_small", "Too few units remain after trimming."
                )
            e = _propensity(t, Z)
        extreme = int(np.sum((e < 0.01) | (e > 0.99))) if Z.shape[1] else 0
        if Z.shape[1] and (np.min(e) < 1e-6 or np.max(e) > 1 - 1e-6):
            raise EngineError(
                "positivity_violation",
                "Some units have an estimated propensity of essentially 0 or 1 (no overlap). Restrict the population or use trimming; the ATE is not estimable there.",
            )
        checks.append(
            AssumptionCheck(
                assumption_id="positivity",
                method="logistic propensity on the adjustment set: share of units with e < 0.01 or e > 0.99",
                statistic=float(extreme),
                finding=("evidence_against" if extreme else "no_evidence_against")
                if Z.shape[1]
                else "not_assessed",
                note=(
                    f"{extreme} units with extreme propensity; estimates rely on extrapolation there."
                    if extreme
                    else "No extreme propensities."
                )
                if Z.shape[1]
                else "No adjustment covariates: overlap holds trivially if both groups are present.",
            )
        )
        w = np.where(t == 1, 1 / e, 1 / (1 - e))
        bal_rows = []
        worst = 0.0
        for j, nm in enumerate(znames):
            raw, wt = _smd(Z[:, j], t), _smd(Z[:, j], t, w)
            worst = max(worst, abs(wt or 0.0))
            bal_rows.append([nm, float(Z[t == 1, j].mean()), float(Z[t == 0, j].mean()), raw, wt])
        if cfg.method == "ipw" and znames:
            checks.append(
                AssumptionCheck(
                    assumption_id="balance",
                    method=f"standardised mean differences after weighting (|SMD| ≤ {SMD_LIMIT})",
                    statistic=worst,
                    finding="evidence_against" if worst > SMD_LIMIT else "no_evidence_against",
                    note=f"Largest weighted |SMD| = {worst:.3f}.",
                )
            )
        diff = float(y[t == 1].mean() - y[t == 0].mean())
        from scipy.stats import norm  # noqa: PLC0415

        z = float(norm.ppf(1 - cfg.alpha / 2))
        rng = np.random.default_rng(cfg.seed)
        if cfg.method == "regression":
            est, se = _ate_regression(t, y, Z)
            lo, hi = est - z * se, est + z * se
            ci_method = "normal, HC3 robust SE"
        else:
            est = _ipw(t, y, e)
            boots = []
            for _ in range(cfg.bootstrap):
                ctx.check_cancelled()
                idx = rng.integers(0, len(t), len(t))
                tb = t[idx]
                if tb.min() == tb.max():
                    continue
                try:
                    eb = np.clip(_propensity(tb, Z[idx]), 1e-6, 1 - 1e-6)
                except EngineError:
                    continue
                boots.append(_ipw(tb, y[idx], eb))
            if len(boots) < 0.9 * cfg.bootstrap:
                raise EngineError(
                    "bootstrap_unstable",
                    "More than 10% of bootstrap resamples failed (sparse overlap); the interval is not reliable.",
                )
            se = float(np.std(boots, ddof=1))
            lo, hi = (
                float(v)
                for v in np.percentile(boots, [100 * cfg.alpha / 2, 100 * (1 - cfg.alpha / 2)])
            )
            ci_method = f"percentile bootstrap ({len(boots)} resamples, propensity refitted, seed {cfg.seed})"
        wald = est / se if se > 0 else None
        p = None if wald is None else float(2 * norm.sf(abs(wald)))
        tables = [ident_table]
        if bal_rows:
            tables.append(
                ResultTable(
                    name="balance",
                    columns=[
                        "covariate",
                        "mean_treated",
                        "mean_control",
                        "smd_raw",
                        "smd_weighted",
                    ],
                    rows=bal_rows,
                    note="Standardised mean differences; weighted = inverse-probability weights (diagnostic for both methods).",
                )
            )
            q = [0, 5, 50, 95, 100]
            tables.append(
                ResultTable(
                    name="overlap",
                    columns=["group", "n", "min", "p5", "median", "p95", "max"],
                    rows=[
                        [g, int((t == v).sum()), *[float(x) for x in np.percentile(e[t == v], q)]]
                        for g, v in (("treated", 1), ("control", 0))
                    ],
                    note="Estimated propensity scores by group.",
                )
            )
        refute: list[list[Any]] = []
        if cfg.refutations:

            def point(tt: Any, yy: Any, ZZ: Any) -> float:
                if cfg.method == "regression":
                    return _ate_regression(tt, yy, ZZ)[0]
                return _ipw(tt, yy, np.clip(_propensity(tt, ZZ), 1e-6, 1 - 1e-6))

            placebo = point(rng.permutation(t), y, Z)
            refute.append(
                [
                    "placebo treatment (permuted)",
                    placebo,
                    "Expected near 0: the permuted treatment has no effect by construction.",
                ]
            )
            rcc = point(t, y, np.column_stack([Z, rng.normal(size=len(t))]))
            refute.append(
                [
                    "random common cause added",
                    rcc,
                    f"Expected close to the estimate ({est:.4g}); change {rcc - est:+.3g}.",
                ]
            )
            subs = []
            for _ in range(10):
                idx = rng.choice(len(t), int(0.8 * len(t)), replace=False)
                if t[idx].min() != t[idx].max():
                    subs.append(point(t[idx], y[idx], Z[idx]))
            refute.append(
                [
                    "random 80% subsets (10)",
                    float(np.mean(subs)) if subs else None,
                    f"Range {min(subs):.4g} to {max(subs):.4g}." if subs else "Not computable.",
                ]
            )
            tables.append(
                ResultTable(
                    name="refutations",
                    columns=["check", "estimate", "note"],
                    rows=refute,
                    note="Robustness checks (DoWhy-style refuters). Passing them does not prove the causal claim; failing one is a reason to revisit the graph or the model.",
                )
            )
        interp = [
            f"Identification: {ident.reason} Adjustment set: {{{', '.join(Zs)}}}."
            if Zs
            else f"Identification: {ident.reason}",
            f"Estimated ATE ({cfg.method}) = {est:.4g} ({100 * (1 - cfg.alpha):.0f}% CI {lo:.4g} to {hi:.4g}); unadjusted difference in means = {diff:.4g}.",
            "This is a causal estimate only if the stated graph is complete and the confirmed assumptions hold; it is not proven by the data.",
        ]
        if not ident.directed_path:
            interp.append(
                "The graph has no directed path from treatment to outcome, so it implies a zero effect; a non-zero estimate signals graph misspecification or sampling noise."
            )
        if extreme:
            interp.append(
                "Some propensities are extreme: the estimate relies on extrapolation for those units; consider trimming (which changes the estimand)."
            )
        return StatisticalResult(
            analysis_kind="causal_ate",
            variables=variables,
            sample=SampleAccounting(
                n_rows=n, n_used=len(t), exclusions=excl, missing_policy=self.missing_policy
            ),
            alpha=cfg.alpha,
            tests=[
                TestStatistic(
                    name="Wald z (ATE = 0)",
                    statistic=finite_or_none(wald),
                    p_value=p,
                    undefined_reason=None if wald is not None else "zero standard error",
                )
            ],
            estimates=[
                Estimate(
                    name="ATE" + (" (overlap population)" if cfg.trim else ""),
                    value=est,
                    se=se,
                    ci_low=lo,
                    ci_high=hi,
                    ci_level=1 - cfg.alpha,
                    ci_method=ci_method,
                ),
                Estimate(
                    name="unadjusted difference in means (association, not causal)", value=diff
                ),
            ],
            tables=tables,
            assumption_checks=checks,
            interpretation=interp,
            charts={
                "balance": {
                    "covariates": znames,
                    "raw": [r[3] for r in bal_rows],
                    "weighted": [r[4] for r in bal_rows],
                }
            }
            if bal_rows
            else {},
        )

    @staticmethod
    def _ident_table(ident: Identification) -> ResultTable:
        rows: list[list[Any]] = [
            ["identified", ident.identified],
            ["strategy", ident.strategy],
            [
                "adjustment set",
                ", ".join(ident.adjustment_set)
                if ident.adjustment_set
                else ("(empty)" if ident.identified else "—"),
            ],
            ["descendants of treatment (never adjusted)", ", ".join(ident.descendants) or "—"],
            ["directed path treatment → outcome", ident.directed_path],
            ["reason", ident.reason],
        ]
        if ident.open_path:
            rows.append(["unblockable back-door path", ident.open_path])
        return ResultTable(
            name="identification",
            columns=["item", "value"],
            rows=rows,
            note="Back-door criterion evaluated on the user-authored graph (not inferred from data).",
        )
