"""Power and sample-size analysis (no data needed).

Solves for one of sample size, power or effect size given the others, using statsmodels'
power classes. The effect size must be stated in standardised units (Cohen's d, Cohen's h
for two proportions, Cohen's f for one-way ANOVA); for two proportions it can be derived
from the anticipated proportions. Sample sizes are rounded **up** to whole units.
"""

from __future__ import annotations

import math
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from axiom_engine.errors import EngineError

PowerTest = Literal["t_one_sample", "t_paired", "t_two_sample", "two_proportions", "anova_oneway"]
CLASS = {
    "t_one_sample": "statsmodels TTestPower (noncentral t)",
    "t_paired": "statsmodels TTestPower on differences (noncentral t)",
    "t_two_sample": "statsmodels TTestIndPower (noncentral t, pooled variance)",
    "two_proportions": "statsmodels NormalIndPower with Cohen's h (arcsine transformation, normal approximation)",
    "anova_oneway": "statsmodels FTestAnovaPower (noncentral F)",
}
EFFECT = {
    "t_one_sample": "Cohen's d = (μ − μ0)/σ",
    "t_paired": "Cohen's d_z = mean difference / SD of differences",
    "t_two_sample": "Cohen's d = (μ1 − μ2)/σ (common SD)",
    "two_proportions": "Cohen's h = 2·asin(√p1) − 2·asin(√p2)",
    "anova_oneway": "Cohen's f = σ_means / σ (f² = η²/(1 − η²))",
}
N_MEANING = {
    "t_one_sample": "observations",
    "t_paired": "pairs",
    "t_two_sample": "observations in group 1 (group 2 = ratio × n)",
    "two_proportions": "observations in group 1 (group 2 = ratio × n)",
    "anova_oneway": "total observations across all groups (balanced design)",
}


class PowerRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    test: PowerTest
    solve_for: Literal["n", "power", "effect_size"]
    effect_size: float | None = Field(
        None, description="Standardised effect (see effect_definition)"
    )
    p1: float | None = Field(
        None, gt=0, lt=1, description="two_proportions: anticipated proportion, group 1"
    )
    p2: float | None = Field(
        None, gt=0, lt=1, description="two_proportions: anticipated proportion, group 2"
    )
    n: float | None = Field(None, gt=1, le=1e9)
    power: float | None = Field(None, gt=0, lt=1)
    alpha: float = Field(0.05, gt=0, lt=0.5)
    alternative: Literal["two-sided", "larger", "smaller"] = "two-sided"
    ratio: float = Field(1.0, gt=0, le=100, description="n2 / n1 (two-sample tests)")
    k_groups: int | None = Field(None, ge=2, le=100, description="anova_oneway: number of groups")

    @model_validator(mode="after")
    def _check(self) -> PowerRequest:
        if self.test == "two_proportions" and (self.p1 is not None or self.p2 is not None):
            if self.p1 is None or self.p2 is None:
                raise ValueError("give both p1 and p2")
            if self.effect_size is not None:
                raise ValueError("give either p1/p2 or effect_size, not both")
            if self.solve_for == "effect_size":
                raise ValueError("cannot solve for the effect size when p1/p2 are given")
        if self.test == "anova_oneway":
            if self.k_groups is None:
                raise ValueError("anova_oneway needs k_groups")
            if self.alternative != "two-sided":
                raise ValueError("the F test has no one-sided alternative")
        given = {"n": self.n, "power": self.power, "effect_size": self.effective_effect}
        missing = [k for k, v in given.items() if v is None]
        if missing != [self.solve_for]:
            raise ValueError(
                f"leave exactly '{self.solve_for}' empty and give the other two of n, power, effect size"
            )
        return self

    @property
    def effective_effect(self) -> float | None:
        if self.test == "two_proportions" and self.p1 is not None and self.p2 is not None:
            return 2 * math.asin(math.sqrt(self.p1)) - 2 * math.asin(math.sqrt(self.p2))
        return self.effect_size


class PowerCurvePoint(BaseModel):
    n: int
    power: float


class PowerResult(BaseModel):
    model_config = ConfigDict(extra="forbid")

    request: PowerRequest
    solved_for: str
    value: float = Field(description="Solved quantity (unrounded)")
    n_required: int | None = Field(None, description="Sample size rounded up (when solving for n)")
    n_total: int | None = None
    effect_size: float
    effect_definition: str
    n_meaning: str
    method: str
    library_version: str
    curve: list[PowerCurvePoint]
    notes: list[str]


def _solver(test: PowerTest):  # type: ignore[no-untyped-def]
    from statsmodels.stats import power as smp  # noqa: PLC0415

    return {
        "t_one_sample": smp.TTestPower(),
        "t_paired": smp.TTestPower(),
        "t_two_sample": smp.TTestIndPower(),
        "two_proportions": smp.NormalIndPower(),
        "anova_oneway": smp.FTestAnovaPower(),
    }[test]


def _power_at(req: PowerRequest, n: float, es: float) -> float:
    s = _solver(req.test)
    if req.test == "anova_oneway":
        return float(s.power(effect_size=es, nobs=n, alpha=req.alpha, k_groups=req.k_groups))
    if req.test in ("t_two_sample", "two_proportions"):
        return float(
            s.power(
                effect_size=es,
                nobs1=n,
                alpha=req.alpha,
                ratio=req.ratio,
                alternative=req.alternative,
            )
        )
    return float(s.power(effect_size=es, nobs=n, alpha=req.alpha, alternative=req.alternative))


def power_analysis(req: PowerRequest) -> PowerResult:
    from axiom_engine.environment import package_version  # noqa: PLC0415

    s = _solver(req.test)
    es = req.effective_effect
    kw: dict[str, object] = {"alpha": req.alpha, "power": req.power, "effect_size": es}
    if req.test == "anova_oneway":
        kw |= {"nobs": req.n, "k_groups": req.k_groups}
    elif req.test in ("t_two_sample", "two_proportions"):
        kw |= {"nobs1": req.n, "ratio": req.ratio, "alternative": req.alternative}
    else:
        kw |= {"nobs": req.n, "alternative": req.alternative}
    if req.solve_for == "effect_size":
        kw["effect_size"] = None
    try:
        value = float(s.solve_power(**kw))
    except (ValueError, RuntimeError, ZeroDivisionError) as exc:
        raise EngineError("power_unsolvable", f"No solution for these inputs: {exc}") from exc
    if not math.isfinite(value):
        raise EngineError("power_unsolvable", "No finite solution for these inputs.")
    effect = value if req.solve_for == "effect_size" else float(es)  # type: ignore[arg-type]
    n_req = n_total = None
    notes = []
    if req.solve_for == "n":
        n_req = math.ceil(value - 1e-9)
        if req.test in ("t_two_sample", "two_proportions"):
            n2 = math.ceil(req.ratio * n_req - 1e-9)
            n_total = n_req + n2
            notes.append(f"Group 1: {n_req}, group 2: {n2} (ratio {req.ratio:g}).")
        elif req.test == "anova_oneway":
            per = math.ceil(n_req / (req.k_groups or 1) - 1e-9)
            n_total = per * (req.k_groups or 1)
            notes.append(f"Balanced design: {per} per group × {req.k_groups} groups = {n_total}.")
        else:
            n_total = n_req
    if req.test == "two_proportions":
        notes.append(
            "Normal approximation on the arcsine scale; exact methods may differ for small n or extreme proportions."
        )
    notes.append(
        "Power analysis depends entirely on the assumed effect size; justify it from prior evidence or the smallest effect of practical interest, not from the observed result (post-hoc power is not informative)."
    )
    base_n = n_req or req.n or 10
    lo, hi = max(3, int(base_n * 0.25)), max(int(base_n * 2.5), 12)
    step = max(1, (hi - lo) // 30)
    curve = [PowerCurvePoint(n=n, power=_power_at(req, n, effect)) for n in range(lo, hi + 1, step)]
    return PowerResult(
        request=req,
        solved_for=req.solve_for,
        value=value,
        n_required=n_req,
        n_total=n_total,
        effect_size=effect,
        effect_definition=EFFECT[req.test],
        n_meaning=N_MEANING[req.test],
        method=CLASS[req.test],
        library_version=f"statsmodels {package_version('statsmodels')}",
        curve=curve,
        notes=notes,
    )
