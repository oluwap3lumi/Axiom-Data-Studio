"""P3.2 diagnostic methods: hand-calculated trend, breakdown, decomposition and anomaly
results; exact reconciliation; property test of the rate/mix identity; invalid inputs."""

from __future__ import annotations

import datetime as dt
import math
from decimal import Decimal
from pathlib import Path
from typing import Any

import numpy as np
import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from axiom_engine.contracts.schema import DatasetSchema, LogicalType
from axiom_engine.errors import EngineError
from tests.stats.helpers import run, table, write_table

D = dt.date
DEC, S, DATE, F, INT = (
    LogicalType.DECIMAL,
    LogicalType.STRING,
    LogicalType.DATE,
    LogicalType.FLOAT,
    LogicalType.INTEGER,
)
SALES = [
    (D(2024, 1, 5), "North", "web", "100.00"),
    (D(2024, 1, 10), "North", "store", "50.00"),
    (D(2024, 1, 20), "South", "web", "30.00"),
    (D(2024, 2, 3), "North", "web", "120.00"),
    (D(2024, 2, 14), "South", "web", "60.00"),
    (D(2024, 2, 20), "South", "store", "40.00"),
    (D(2024, 4, 2), "North", "web", "80.00"),
    (None, "South", "web", "10.00"),
]
REVENUE = {"name": "Revenue", "kind": "sum", "column": "revenue"}
JAN = [{"column": "day", "op": "between", "values": ["2024-01-01", "2024-01-31"]}]
FEB = [{"column": "day", "op": "between", "values": ["2024-02-01", "2024-02-29"]}]


@pytest.fixture
def sales(tmp_path: Path) -> tuple[Path, DatasetSchema]:
    return write_table(
        tmp_path / "sales.parquet",
        {
            "day": (DATE, [r[0] for r in SALES]),
            "region": (S, [r[1] for r in SALES]),
            "channel": (S, [r[2] for r in SALES]),
            "revenue": (DEC, [Decimal(r[3]) for r in SALES]),
        },
        units={"revenue": "USD"},
    )


def test_trend_monthly_sum_with_gap_and_incomplete_period(
    tmp_path: Path, sales: tuple[Path, DatasetSchema]
) -> None:
    p, s = sales
    env = run(
        tmp_path,
        "diag.kpi_trend",
        p,
        s,
        {"metric": REVENUE, "time_column": "day", "grain": "month"},
    )
    rows = {r["period"]: r for r in table(env, "trend")}
    assert list(rows) == ["2024-01-01", "2024-02-01", "2024-03-01", "2024-04-01"]
    assert rows["2024-01-01"]["value"] == 180 and rows["2024-02-01"]["value"] == 220
    feb = rows["2024-02-01"]
    assert feb["change"] == 40 and math.isclose(feb["pct_change"], 100 * 40 / 180)
    mar = rows["2024-03-01"]
    assert mar["n_rows"] == 0 and mar["value"] is None and mar["note"] == "no rows in this period"
    assert rows["2024-04-01"]["pct_change"] is None  # previous period undefined
    assert env.result.sample.exclusions[0].model_dump() == {
        "reason": "time value is NULL",
        "count": 1,
    }
    assert env.result.sample.n_used == 7
    assert "may be incomplete" in env.result.interpretation[0]  # April data through 04-02
    assert "do not establish causes" in env.result.interpretation[-1]


def test_trend_proportion_reports_percentage_points(
    tmp_path: Path, sales: tuple[Path, DatasetSchema]
) -> None:
    p, s = sales
    web_share = {
        "name": "Web share",
        "kind": "ratio",
        "numerator": {
            "agg": "count",
            "filters": [{"column": "channel", "op": "eq", "value": "web"}],
        },
        "denominator": {"agg": "count"},
        "proportion": True,
    }
    env = run(
        tmp_path,
        "diag.kpi_trend",
        p,
        s,
        {"metric": web_share, "time_column": "day", "grain": "quarter"},
    )
    rows = table(env, "trend")
    q1, q2 = rows[0], rows[1]
    assert q1["numerator"] == 4 and q1["denominator"] == 6
    assert math.isclose(q1["value"], 4 / 6) and q2["value"] == 1.0
    assert math.isclose(q2["pp_change"], 100 * (1 - 4 / 6))
    assert math.isclose(q2["pct_change"], 100 * (1 - 4 / 6) / (4 / 6))


def test_breakdown_shares_pareto_and_exact_reconciliation(
    tmp_path: Path, sales: tuple[Path, DatasetSchema]
) -> None:
    p, s = sales
    env = run(tmp_path, "diag.breakdown", p, s, {"metric": REVENUE, "dimensions": ["region"]})
    seg = {r["region"]: r for r in table(env, "segments")}
    assert seg["North"]["value"] == 350 and seg["South"]["value"] == 140
    assert math.isclose(seg["North"]["share"], 350 / 490)
    assert seg["South"]["cumulative_share"] == pytest.approx(1.0)
    recon = table(env, "reconciliation")[0]
    assert recon == {
        "quantity": "numerator",
        "total": 490,
        "sum_of_segments": 490,
        "residual": 0,
        "tolerance": 0.0,
        "reconciled": True,
    }
    assert env.result.assumption_checks[0].finding == "no_evidence_against"
    assert env.result.interpretation[0].startswith("2 of 2 segments account")
    # drill-down: North only, by channel
    drill = dict(REVENUE, filters=[{"column": "region", "op": "eq", "value": "North"}])
    env2 = run(tmp_path, "diag.breakdown", p, s, {"metric": drill, "dimensions": ["channel"]})
    assert {r["channel"]: r["value"] for r in table(env2, "segments")} == {"web": 300, "store": 50}


def test_breakdown_top_n_other_row_still_reconciles(
    tmp_path: Path, sales: tuple[Path, DatasetSchema]
) -> None:
    p, s = sales
    env = run(
        tmp_path,
        "diag.breakdown",
        p,
        s,
        {"metric": REVENUE, "dimensions": ["region", "channel"], "top_n": 2},
    )
    rows = table(env, "segments")
    assert len(rows) == 3 and rows[-1]["region"].startswith("(other")
    assert sum(Decimal(str(r["value"])) for r in rows) == 490
    assert table(env, "segments") and env.result.tables[0].truncated


def test_variance_additive_contributions_reconcile_exactly(
    tmp_path: Path, sales: tuple[Path, DatasetSchema]
) -> None:
    p, s = sales
    env = run(
        tmp_path,
        "diag.variance",
        p,
        s,
        {
            "metric": REVENUE,
            "dimension": "region",
            "baseline": JAN,
            "comparison": FEB,
            "baseline_label": "Jan",
            "comparison_label": "Feb",
        },
    )
    contrib = {r["region"]: r for r in table(env, "contributions")}
    assert contrib["North"]["contribution"] == -30 and contrib["South"]["contribution"] == 70
    assert contrib["North"]["share_of_change"] == -0.75
    assert contrib["South"]["share_of_change"] == 1.75
    recon = table(env, "reconciliation")[0]
    assert recon["total_change"] == 40 and recon["residual"] == 0 and recon["reconciled"]
    assert env.status.value == "succeeded"
    assert "Largest positive contribution: South" in " ".join(env.result.interpretation)


def test_variance_ratio_rate_mix_hand_calculated(
    tmp_path: Path, sales: tuple[Path, DatasetSchema]
) -> None:
    # mean revenue per sale. Jan: North 75 (w 2/3), South 30 (w 1/3) → 60.
    # Feb: North 120 (w 1/3), South 50 (w 2/3) → 73.33.
    p, s = sales
    env = run(
        tmp_path,
        "diag.variance",
        p,
        s,
        {
            "metric": {"name": "Avg sale", "kind": "mean", "column": "revenue"},
            "dimension": "region",
            "baseline": JAN,
            "comparison": FEB,
        },
    )
    c = {r["region"]: r for r in table(env, "contributions")}
    assert c["North"]["mix_effect"] == pytest.approx(-32.5)
    assert c["North"]["rate_effect"] == pytest.approx(22.5)
    assert c["South"]["mix_effect"] == pytest.approx(40 / 3)
    assert c["South"]["rate_effect"] == pytest.approx(10.0)
    recon = table(env, "reconciliation")[0]
    assert recon["total_change"] == pytest.approx(220 / 3 - 60) and recon["reconciled"]


@settings(max_examples=50, deadline=None)
@given(
    data=st.lists(
        st.tuples(
            st.sampled_from(["a", "b", "c", "d"]),
            st.booleans(),
            st.integers(0, 10_000),
        ),
        min_size=2,
        max_size=60,
    )
)
def test_rate_mix_decomposition_reconciles_property(
    tmp_path_factory: pytest.TempPathFactory, data: list[tuple[str, bool, int]]
) -> None:
    """Property: rate + mix effects sum to the overall change in the mean."""
    seg = [d[0] for d in data]
    period = ["B" if d[1] else "A" for d in data]
    value = [float(d[2]) for d in data]
    if len(set(period)) < 2:
        return
    tmp = tmp_path_factory.mktemp("prop")
    p, s = write_table(tmp / "p.parquet", {"seg": (S, seg), "period": (S, period), "v": (F, value)})
    env = run(
        tmp,
        "diag.variance",
        p,
        s,
        {
            "metric": {"name": "mean v", "kind": "mean", "column": "v"},
            "dimension": "seg",
            "baseline": [{"column": "period", "op": "eq", "value": "A"}],
            "comparison": [{"column": "period", "op": "eq", "value": "B"}],
        },
    )
    a = np.array([v for v, per in zip(value, period, strict=True) if per == "A"])
    b = np.array([v for v, per in zip(value, period, strict=True) if per == "B"])
    recon = table(env, "reconciliation")[0]
    assert recon["reconciled"]
    assert math.isclose(recon["total_change"], b.mean() - a.mean(), rel_tol=1e-9, abs_tol=1e-9)
    total = sum(r["contribution"] for r in table(env, "contributions"))
    assert math.isclose(total, b.mean() - a.mean(), rel_tol=1e-9, abs_tol=1e-6)


def test_anomaly_trailing_robust_z(tmp_path: Path) -> None:
    values = [100, 102, 98, 101, 99, 100, 103, 97, 100, 101, 150, 100]
    days = [D(2024, 3, i + 1) for i in range(len(values))]
    p, s = write_table(
        tmp_path / "a.parquet", {"day": (DATE, days), "v": (F, [float(v) for v in values])}
    )
    env = run(
        tmp_path,
        "diag.anomaly",
        p,
        s,
        {
            "metric": {"name": "v", "kind": "sum", "column": "v"},
            "time_column": "day",
            "grain": "day",
            "window": 8,
        },
    )
    rows = table(env, "anomalies")
    assert all(r["flagged"] is None for r in rows[:8])  # insufficient history
    spike = rows[10]
    hist = np.array(values[2:10], dtype=float)
    med = float(np.median(hist))
    scale = 1.4826 * float(np.median(np.abs(hist - med)))
    assert spike["flagged"] and spike["side"] == "above"
    assert math.isclose(spike["score"], (150 - med) / scale, rel_tol=1e-12)
    assert [r["period"] for r in rows if r["flagged"]] == ["2024-03-11"]  # only past data used
    assert "2 of" not in env.result.interpretation[0] and "1 of 4" in env.result.interpretation[0]


def test_anomaly_constant_history_flags_departure_without_score(tmp_path: Path) -> None:
    values = [5.0] * 6 + [6.0]
    days = [D(2024, 1, i + 1) for i in range(7)]
    p, s = write_table(tmp_path / "c.parquet", {"day": (DATE, days), "v": (F, values)})
    env = run(
        tmp_path,
        "diag.anomaly",
        p,
        s,
        {
            "metric": {"name": "v", "kind": "sum", "column": "v"},
            "time_column": "day",
            "grain": "day",
            "window": 3,
        },
    )
    last = table(env, "anomalies")[-1]
    assert last["flagged"] and last["score"] is None and "constant" in last["note"]


@pytest.mark.parametrize(
    ("method", "cfg", "code"),
    [
        (
            "diag.variance",
            {
                "metric": {"name": "n", "kind": "count_distinct", "column": "region"},
                "dimension": "channel",
                "baseline": JAN,
                "comparison": FEB,
            },
            "non_additive_metric",
        ),
        ("diag.kpi_trend", {"metric": REVENUE, "time_column": "region"}, "invalid_variable"),
        (
            "diag.breakdown",
            {"metric": {"name": "x", "kind": "sum", "column": "region"}, "dimensions": ["day"]},
            "invalid_variable",
        ),
        (
            "diag.breakdown",
            {"metric": {"name": "x", "kind": "ratio"}, "dimensions": ["day"]},
            "invalid_config",
        ),
        (
            "diag.breakdown",
            {
                "metric": dict(REVENUE, filters=[{"column": "nope", "op": "eq", "value": 1}]),
                "dimensions": ["region"],
            },
            "unknown_column",
        ),
        (
            "diag.breakdown",
            {
                "metric": dict(REVENUE, filters=[{"column": "day", "op": "eq", "value": "soon"}]),
                "dimensions": ["region"],
            },
            "invalid_value",
        ),
    ],
)
def test_invalid_diagnostic_configs(
    tmp_path: Path,
    sales: tuple[Path, DatasetSchema],
    method: str,
    cfg: dict[str, Any],
    code: str,
) -> None:
    p, s = sales
    with pytest.raises(EngineError) as exc:
        run(tmp_path, method, p, s, cfg)
    assert exc.value.code == code


def test_zero_denominator_is_undefined_not_zero(tmp_path: Path) -> None:
    p, s = write_table(
        tmp_path / "z.parquet",
        {"g": (S, ["a", "b"]), "num": (INT, [1, 2]), "den": (INT, [0, 4])},
    )
    metric = {
        "name": "r",
        "kind": "ratio",
        "numerator": {"agg": "sum", "column": "num"},
        "denominator": {"agg": "sum", "column": "den"},
    }
    env = run(tmp_path, "diag.breakdown", p, s, {"metric": metric, "dimensions": ["g"]})
    seg = {r["g"]: r for r in table(env, "segments")}
    assert seg["a"]["value"] is None and seg["a"]["note"] == "denominator is 0"
    assert seg["b"]["value"] == 0.5
