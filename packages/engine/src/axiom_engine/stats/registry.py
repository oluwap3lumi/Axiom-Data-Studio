"""Registry of built-in statistical methods (stable ids; versioned implementations)."""

from __future__ import annotations

from functools import lru_cache

from axiom_engine.causal.ate import CausalAteMethod
from axiom_engine.causal.did import DiDMethod
from axiom_engine.contracts.stats import MethodInfo
from axiom_engine.errors import EngineError
from axiom_engine.stats.categorical import CrosstabMethod, FrequencyMethod, MissingnessMethod
from axiom_engine.stats.contingency import ChiSquareMethod, FisherMethod
from axiom_engine.stats.core import StatMethod
from axiom_engine.stats.correlation import CorrelationMethod
from axiom_engine.stats.descriptive import OutlierMethod, SummaryMethod
from axiom_engine.stats.diagnostic import (
    AnomalyMethod,
    BreakdownMethod,
    TrendMethod,
    VarianceMethod,
)
from axiom_engine.stats.inference import (
    AnovaMethod,
    IndependentTMethod,
    KruskalMethod,
    MannWhitneyMethod,
    OneSampleTMethod,
    PairedTMethod,
    WilcoxonMethod,
)
from axiom_engine.stats.regression import LinearRegressionMethod, LogisticRegressionMethod
from axiom_engine.stats.resampling import BootstrapMethod, PAdjustMethod, PermutationMethod

BUILTIN_METHODS: tuple[type[StatMethod], ...] = (
    SummaryMethod,
    FrequencyMethod,
    CrosstabMethod,
    MissingnessMethod,
    OutlierMethod,
    TrendMethod,
    BreakdownMethod,
    VarianceMethod,
    AnomalyMethod,
    OneSampleTMethod,
    PairedTMethod,
    IndependentTMethod,
    MannWhitneyMethod,
    WilcoxonMethod,
    AnovaMethod,
    KruskalMethod,
    ChiSquareMethod,
    FisherMethod,
    BootstrapMethod,
    PermutationMethod,
    PAdjustMethod,
    CorrelationMethod,
    LinearRegressionMethod,
    LogisticRegressionMethod,
    CausalAteMethod,
    DiDMethod,
)


@lru_cache(maxsize=1)
def method_registry() -> dict[str, StatMethod]:
    out: dict[str, StatMethod] = {}
    for cls in BUILTIN_METHODS:
        m = cls()
        if m.id in out:
            raise RuntimeError(f"duplicate method id {m.id}")
        out[m.id] = m
    return out


def get_method(method_id: str) -> StatMethod:
    try:
        return method_registry()[method_id]
    except KeyError:
        raise EngineError(
            "unknown_method", f"Unknown statistical method '{method_id[:64]}'."
        ) from None


def list_methods() -> list[MethodInfo]:
    return [m.info() for m in method_registry().values()]
