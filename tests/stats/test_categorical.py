"""desc.frequency, desc.crosstab, desc.missingness: hand-counted fixtures, statsmodels
Wilson intervals, exactness of native values, missing/non-finite handling and limits."""

from __future__ import annotations

import datetime as dt
import math
from pathlib import Path

import pytest
from statsmodels.stats.proportion import proportion_confint

from axiom_engine.contracts.schema import LogicalType
from axiom_engine.errors import EngineError
from tests.stats.helpers import run, table, write_table

F, INT, S, D, B = (
    LogicalType.FLOAT,
    LogicalType.INTEGER,
    LogicalType.STRING,
    LogicalType.DATE,
    LogicalType.BOOLEAN,
)


def test_frequency_counts_percentages_and_wilson(tmp_path: Path) -> None:
    v = ["a", "b", "a", None, "c", "a", "b", None]
    p, s = write_table(tmp_path / "f.parquet", {"v": (S, v)})
    env = run(tmp_path, "desc.frequency", p, s, {"variable": {"column": "v"}})
    rows = table(env, "frequencies")
    assert [(r["value"], r["kind"], r["count"]) for r in rows] == [
        ("a", "value", 3),
        ("b", "value", 2),
        ("c", "value", 1),
        (None, "missing", 2),
    ]
    a = rows[0]
    assert a["percent"] == 37.5 and a["valid_percent"] == 50.0
    assert a["cumulative_valid_percent"] is None  # nominal: no cumulative percentages
    lo, hi = proportion_confint(3, 6, alpha=0.05, method="wilson")
    assert math.isclose(a["ci_low_percent"], 100 * lo, rel_tol=1e-9)
    assert math.isclose(a["ci_high_percent"], 100 * hi, rel_tol=1e-9)
    assert env.result.sample.n_used == 6 and env.result.sample.n_rows == 8
    assert "Most frequent: a" in env.result.interpretation[1]


def test_frequency_ordered_scale_and_exact_native_values(tmp_path: Path) -> None:
    big = 2**60 + 1  # not representable as float64
    v = [3, 1, big, 3, None, 1, 1]
    p, s = write_table(tmp_path / "o.parquet", {"v": (INT, v)})
    env = run(tmp_path, "desc.frequency", p, s, {"variable": {"column": "v", "scale": "ordinal"}})
    rows = table(env, "frequencies")
    assert [r["value"] for r in rows] == [1, 3, str(big), None]  # value order; big int exact
    assert [r["cumulative_valid_percent"] for r in rows[:3]] == [50.0, 100 * 5 / 6, 100.0]


def test_frequency_nan_is_its_own_kind_and_weighted(tmp_path: Path) -> None:
    v = [1.5, float("nan"), 1.5, None, float("inf"), 2.0]
    w = [2, 1, 1, 4, 1, 0]
    p, s = write_table(tmp_path / "n.parquet", {"v": (F, v), "w": (INT, w)})
    env = run(tmp_path, "desc.frequency", p, s, {"variable": {"column": "v"}, "weight": "w"})
    rows = table(env, "frequencies")
    kinds = {(r["value"], r["kind"]): r["count"] for r in rows}
    assert kinds[(1.5, "value")] == 3  # weighted 2 + 1
    assert kinds[(None, "missing")] == 4
    assert kinds[("nan", "non-finite")] == 1 and kinds[("inf", "non-finite")] == 1
    assert (2.0, "value") not in kinds  # weight 0 excluded and reported
    assert rows[0]["ci_low_percent"] is None  # no intervals for weighted tables
    assert any(n.code == "continuous_frequency" for n in env.warnings)
    assert {"reason": "weight 'w' is 0", "count": 1} in [
        e.model_dump() for e in env.result.sample.exclusions
    ]


def test_frequency_dates_and_booleans(tmp_path: Path) -> None:
    d = [dt.date(2024, 1, 2), dt.date(2024, 1, 1), dt.date(2024, 1, 2)]
    p, s = write_table(tmp_path / "d.parquet", {"d": (D, d), "b": (B, [True, False, True])})
    rows = table(
        run(tmp_path, "desc.frequency", p, s, {"variable": {"column": "d"}}), "frequencies"
    )
    assert [r["value"] for r in rows] == ["2024-01-01", "2024-01-02"]  # interval scale: by value
    rows = table(
        run(tmp_path, "desc.frequency", p, s, {"variable": {"column": "b"}}), "frequencies"
    )
    assert [(r["value"], r["count"]) for r in rows] == [(True, 2), (False, 1)]


def test_crosstab_counts_margins_and_percentages(tmp_path: Path) -> None:
    r = ["x", "x", "y", "y", "y", None]
    c = ["p", "q", "p", "p", "q", "q"]
    p, s = write_table(tmp_path / "x.parquet", {"r": (S, r), "c": (S, c)})
    env = run(
        tmp_path, "desc.crosstab", p, s, {"rows": {"column": "r"}, "columns": {"column": "c"}}
    )
    wide = table(env, "counts")
    assert wide == [
        {"r": "x", "p": 1, "q": 1, "Total": 2},
        {"r": "y", "p": 2, "q": 1, "Total": 3},
        {"r": "(missing)", "p": 0, "q": 1, "Total": 1},
        {"r": "Total", "p": 3, "q": 3, "Total": 6},
    ]
    cells = {(x["r"], x["c"]): x for x in table(env, "cells")}
    yp = cells[("y", "p")]
    assert math.isclose(yp["row_percent"], 200 / 3) and math.isclose(yp["column_percent"], 200 / 3)
    assert math.isclose(yp["total_percent"], 100 / 3)
    excl = run(
        tmp_path,
        "desc.crosstab",
        p,
        s,
        {"rows": {"column": "r"}, "columns": {"column": "c"}, "include_missing": False},
    )
    assert table(excl, "counts")[-1]["Total"] == 5
    assert excl.result.sample.exclusions[0].count == 1


def test_crosstab_limits_and_types(tmp_path: Path) -> None:
    p, s = write_table(
        tmp_path / "l.parquet",
        {"a": (INT, list(range(150))), "b": (S, ["k"] * 150), "f": (F, [0.5] * 150)},
    )
    with pytest.raises(EngineError) as exc:
        run(tmp_path, "desc.crosstab", p, s, {"rows": {"column": "a"}, "columns": {"column": "b"}})
    assert exc.value.code == "too_many_categories"
    with pytest.raises(EngineError) as exc:
        run(tmp_path, "desc.crosstab", p, s, {"rows": {"column": "f"}, "columns": {"column": "b"}})
    assert exc.value.code == "invalid_variable"
    with pytest.raises(EngineError):
        run(tmp_path, "desc.crosstab", p, s, {"rows": {"column": "b"}, "columns": {"column": "b"}})


def test_missingness_counts_kinds_and_patterns(tmp_path: Path) -> None:
    p, s = write_table(
        tmp_path / "m.parquet",
        {
            "a": (F, [1.0, None, float("nan"), 4.0, None]),
            "b": (S, ["x", " ", None, "", "y"]),
            "c": (INT, [1, 2, 3, 4, None]),
        },
    )
    env = run(tmp_path, "desc.missingness", p, s, {})
    cols = {r["column"]: r for r in table(env, "columns")}
    assert (cols["a"]["n_null"], cols["a"]["n_nonfinite"], cols["a"]["n_blank"]) == (2, 1, None)
    assert (cols["b"]["n_null"], cols["b"]["n_nonfinite"], cols["b"]["n_blank"]) == (1, None, 2)
    assert cols["c"]["n_null"] == 1 and cols["a"]["pct_null"] == 40.0
    patterns = {r["missing_columns"]: r["rows"] for r in table(env, "patterns")}
    # rows: none | a | b | none | a,c
    assert patterns == {"(none missing)": 2, "a": 1, "b": 1, "a, c": 1}
    # complete = no NULL and no NaN in any column: rows 1 and 4 (a blank string is not missing)
    assert env.result.interpretation[0].startswith("2 of 5 rows")


def test_unknown_column_and_method(tmp_path: Path) -> None:
    p, s = write_table(tmp_path / "u.parquet", {"a": (INT, [1])})
    with pytest.raises(EngineError) as exc:
        run(tmp_path, "desc.frequency", p, s, {"variable": {"column": "zz"}})
    assert exc.value.code == "unknown_column"
    with pytest.raises(EngineError) as exc:
        run(tmp_path, "desc.nope", p, s, {})
    assert exc.value.code == "unknown_method"
