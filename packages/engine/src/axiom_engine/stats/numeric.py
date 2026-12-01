"""Pure numeric routines for descriptive statistics (no I/O, unit-tested in isolation).

Conventions (documented in docs/methods/descriptive.md):

* **Weights.** ``frequency`` weights are non-negative integer replication counts: every
  statistic equals the unweighted statistic of the expanded data (N = Σw). ``analytic``
  (reliability) weights express relative precision: the mean is Σwx/Σw and the "sample"
  variance uses the unbiased reliability-weight denominator V1 − V2/V1 (V1 = Σw, V2 = Σw²);
  N is the row count and the effective sample size is V1²/V2. Quantiles, shape and the
  standard error are not defined for analytic weights here (``None`` + reason).
* **Variance/SD.** ``sample`` divides by N − 1 (unbiased variance); ``population`` by N.
* **Shape.** ``sample`` → adjusted Fisher–Pearson skewness G1 and excess kurtosis G2
  (as SAS/SPSS/Excel and ``scipy.stats.skew/kurtosis(bias=False)``); ``population`` → the
  moment ratios g1 and g2. Undefined for zero variance or too few observations.
* **Moments** use the corrected two-pass algorithm (Chan, Golub & LeVeque 1983) on
  float64, which keeps NIST StRD univariate certified values to ≥ 9 significant digits.
* **Quantiles** are Hyndman & Fan (1996) sample quantiles; the method names match NumPy's
  ``numpy.quantile(method=...)``. With frequency weights they are evaluated on the
  (virtual) expanded sample without materialising it.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Any, Literal

import numpy as np

QuantileMethod = Literal["linear", "hazen", "weibull", "median_unbiased"]
WeightType = Literal["frequency", "analytic"]
Convention = Literal["sample", "population"]

QUANTILE_METHOD_INFO: dict[str, str] = {
    "linear": "Hyndman–Fan type 7 (R/NumPy/Excel PERCENTILE.INC default)",
    "hazen": "Hyndman–Fan type 5 (piecewise linear, midpoints)",
    "weibull": "Hyndman–Fan type 6 (Minitab/SPSS, Excel PERCENTILE.EXC)",
    "median_unbiased": "Hyndman–Fan type 8 (approximately median-unbiased; recommended by H&F)",
}


def _virtual_index(n: float, p: float, method: QuantileMethod) -> float:
    """0-based (possibly fractional) index into the sorted sample of size ``n``."""
    if method == "linear":
        h = (n - 1) * p
    elif method == "hazen":
        h = n * p - 0.5
    elif method == "weibull":
        h = (n + 1) * p - 1
    else:  # median_unbiased
        h = (n + 1 / 3) * p + 1 / 3 - 1
    return min(max(h, 0.0), n - 1)


def quantiles(
    x: Any, ps: list[float], method: QuantileMethod = "linear", weights: Any | None = None
) -> list[float]:
    """Sample quantiles of finite ``x``; ``weights`` are integer frequency weights.

    Raises ValueError for an empty sample.
    """
    x = np.asarray(x, dtype=np.float64)
    if weights is None:
        if x.size == 0:
            raise ValueError("empty sample")
        return [float(v) for v in np.quantile(x, ps, method=method)]
    w = np.asarray(weights, dtype=np.float64)
    keep = w > 0
    x, w = x[keep], w[keep]
    if x.size == 0:
        raise ValueError("empty sample")
    order = np.argsort(x, kind="stable")
    xs, cum = x[order], np.cumsum(w[order])
    n = float(cum[-1])

    def at(k: int) -> float:  # value of the k-th (0-based) element of the expanded sample
        return float(xs[int(np.searchsorted(cum, k, side="right"))])

    out = []
    for p in ps:
        h = _virtual_index(n, p, method)
        lo = math.floor(h)
        frac = h - lo
        a = at(lo)
        if frac == 0:
            out.append(a)
            continue
        b = at(min(lo + 1, int(n) - 1))
        out.append(a + frac * (b - a))
    return out


@dataclass(frozen=True)
class Moments:
    n: float  # Σw (frequency/unweighted) or row count (analytic)
    sum_w: float
    n_eff: float | None  # analytic weights only
    mean: float
    m2: float  # Σ w (x - mean)²
    m3: float
    m4: float
    total: float  # Σ w x
    v2: float  # Σ w² (analytic)


def moments(x: Any, weights: Any | None = None, weight_type: WeightType = "frequency") -> Moments:
    """Corrected two-pass weighted central moment sums. ``x`` must be finite, non-empty."""
    x = np.asarray(x, dtype=np.float64)
    w = np.ones_like(x) if weights is None else np.asarray(weights, dtype=np.float64)
    sw = float(np.sum(w))
    if x.size == 0 or sw <= 0:
        raise ValueError("empty sample")
    m0 = float(np.sum(w * x)) / sw
    d0 = x - m0
    mean = m0 + float(np.sum(w * d0)) / sw  # correction term (≈0 in exact arithmetic)
    d = x - mean
    d2 = d * d
    m2 = float(np.sum(w * d2)) - float(np.sum(w * d)) ** 2 / sw
    m2 = max(m2, 0.0)
    analytic = weights is not None and weight_type == "analytic"
    v2 = float(np.sum(w * w))
    return Moments(
        n=float(x.size) if analytic else sw,
        sum_w=sw,
        n_eff=(sw * sw / v2) if analytic else None,
        mean=mean,
        m2=m2,
        m3=float(np.sum(w * d2 * d)),
        m4=float(np.sum(w * d2 * d2)),
        total=float(np.sum(w * x)),
        v2=v2,
    )


Value = tuple[float | None, str | None]  # (value, undefined_reason)


def variance(m: Moments, convention: Convention, weight_type: WeightType | None) -> Value:
    if weight_type == "analytic":
        if convention == "population":
            return m.m2 / m.sum_w, None
        denom = m.sum_w - m.v2 / m.sum_w
        if denom <= 0:
            return None, "needs at least two observations with positive weight"
        return m.m2 / denom, None
    if convention == "population":
        return m.m2 / m.n, None
    if m.n < 2:
        return None, "sample variance needs at least 2 observations"
    return m.m2 / (m.n - 1), None


def skewness(m: Moments, convention: Convention, weight_type: WeightType | None) -> Value:
    if weight_type == "analytic":
        return None, "shape statistics are not defined for analytic weights"
    if m.m2 <= 0:
        return None, "zero variance (all values equal)"
    n = m.n
    g1 = (m.m3 / n) / (m.m2 / n) ** 1.5
    if convention == "population":
        return g1, None
    if n < 3:
        return None, "adjusted skewness needs at least 3 observations"
    return g1 * math.sqrt(n * (n - 1)) / (n - 2), None


def excess_kurtosis(m: Moments, convention: Convention, weight_type: WeightType | None) -> Value:
    if weight_type == "analytic":
        return None, "shape statistics are not defined for analytic weights"
    if m.m2 <= 0:
        return None, "zero variance (all values equal)"
    n = m.n
    g2 = (m.m4 / n) / (m.m2 / n) ** 2 - 3
    if convention == "population":
        return g2, None
    if n < 4:
        return None, "adjusted kurtosis needs at least 4 observations"
    return ((n + 1) * g2 + 6) * (n - 1) / ((n - 2) * (n - 3)), None


def wilson_interval(k: float, n: float, level: float) -> tuple[float, float] | None:
    """Wilson score interval for a binomial proportion (None when n = 0)."""
    from scipy import stats  # noqa: PLC0415

    if n <= 0:
        return None
    z = float(stats.norm.ppf(1 - (1 - level) / 2))
    p = k / n
    denom = 1 + z * z / n
    centre = (p + z * z / (2 * n)) / denom
    half = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n)) / denom
    return max(0.0, centre - half), min(1.0, centre + half)


def t_interval(mean: float, sd: float, n: float, level: float) -> tuple[float, float, float]:
    """(se, low, high) Student-t interval for a mean; requires n ≥ 2."""
    from scipy import stats  # noqa: PLC0415

    se = sd / math.sqrt(n)
    q = float(stats.t.ppf(1 - (1 - level) / 2, n - 1))
    return se, mean - q * se, mean + q * se


def lre(estimate: float, certified: float) -> float:
    """Log relative error (number of correct significant digits), as used by NIST StRD."""
    if estimate == certified:
        return 15.0
    if certified == 0:
        return -math.log10(abs(estimate))
    return -math.log10(abs(estimate - certified) / abs(certified))
