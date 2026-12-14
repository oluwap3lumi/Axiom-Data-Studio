"""Registry of built-in statistical methods (stable ids; versioned implementations).

Lazy by design: ``get_method`` imports only the module that implements the requested method,
so a job process running one method does not import every scientific module (job start-up
time is part of cancellation responsiveness). ``method_registry`` loads all of them (API
listing, workflow node registry).
"""

from __future__ import annotations

import importlib
from functools import cache

from axiom_engine.contracts.stats import MethodInfo
from axiom_engine.errors import EngineError
from axiom_engine.stats.core import StatMethod

# id → (module, class). The id is asserted to equal the class attribute on load.
BUILTIN_METHODS: dict[str, tuple[str, str]] = {
    "desc.summary": ("axiom_engine.stats.descriptive", "SummaryMethod"),
    "desc.frequency": ("axiom_engine.stats.categorical", "FrequencyMethod"),
    "desc.crosstab": ("axiom_engine.stats.categorical", "CrosstabMethod"),
    "desc.missingness": ("axiom_engine.stats.categorical", "MissingnessMethod"),
    "desc.outliers": ("axiom_engine.stats.descriptive", "OutlierMethod"),
    "diag.kpi_trend": ("axiom_engine.stats.diagnostic", "TrendMethod"),
    "diag.breakdown": ("axiom_engine.stats.diagnostic", "BreakdownMethod"),
    "diag.variance": ("axiom_engine.stats.diagnostic", "VarianceMethod"),
    "diag.anomaly": ("axiom_engine.stats.diagnostic", "AnomalyMethod"),
    "test.t_one_sample": ("axiom_engine.stats.inference", "OneSampleTMethod"),
    "test.t_paired": ("axiom_engine.stats.inference", "PairedTMethod"),
    "test.t_independent": ("axiom_engine.stats.inference", "IndependentTMethod"),
    "test.mann_whitney": ("axiom_engine.stats.inference", "MannWhitneyMethod"),
    "test.wilcoxon": ("axiom_engine.stats.inference", "WilcoxonMethod"),
    "test.anova_oneway": ("axiom_engine.stats.inference", "AnovaMethod"),
    "test.kruskal": ("axiom_engine.stats.inference", "KruskalMethod"),
    "test.chi_square": ("axiom_engine.stats.contingency", "ChiSquareMethod"),
    "test.fisher_exact": ("axiom_engine.stats.contingency", "FisherMethod"),
    "test.bootstrap_ci": ("axiom_engine.stats.resampling", "BootstrapMethod"),
    "test.permutation": ("axiom_engine.stats.resampling", "PermutationMethod"),
    "test.p_adjust": ("axiom_engine.stats.resampling", "PAdjustMethod"),
    "corr.matrix": ("axiom_engine.stats.correlation", "CorrelationMethod"),
    "reg.linear": ("axiom_engine.stats.regression", "LinearRegressionMethod"),
    "reg.logistic": ("axiom_engine.stats.regression", "LogisticRegressionMethod"),
    "causal.ate": ("axiom_engine.causal.ate", "CausalAteMethod"),
    "causal.did": ("axiom_engine.causal.did", "DiDMethod"),
    "mech.fit": ("axiom_engine.mechanistic.model", "MechFitMethod"),
}


@cache
def _load(method_id: str) -> StatMethod:
    module, name = BUILTIN_METHODS[method_id]
    cls = getattr(importlib.import_module(module), name)
    method: StatMethod = cls()
    if method.id != method_id:
        raise RuntimeError(
            f"registry id {method_id} does not match {module}.{name}.id = {method.id}"
        )
    return method


def method_registry() -> dict[str, StatMethod]:
    return {mid: _load(mid) for mid in BUILTIN_METHODS}


def get_method(method_id: str) -> StatMethod:
    if method_id not in BUILTIN_METHODS:
        raise EngineError("unknown_method", f"Unknown statistical method '{method_id[:64]}'.")
    return _load(method_id)


def list_methods() -> list[MethodInfo]:
    return [m.info() for m in method_registry().values()]
