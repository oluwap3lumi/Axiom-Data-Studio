"""Golden tests: import + exact profile of hand-built fixtures.

Expected values are derived by hand (shown in comments) and cross-checked against the
Python standard library ``statistics`` module, an implementation independent of DuckDB.
"""

from __future__ import annotations

import math
import statistics
from pathlib import Path

import pytest

from axiom_engine.contracts.ingestion import ColumnSpec, CsvDialect, ImportOptions
from axiom_engine.contracts.profile import ColumnProfile, DatasetProfile, ProfileConfig
from axiom_engine.contracts.schema import LogicalType
from axiom_engine.execution.context import ExecutionContext
from axiom_engine.ingestion.csv import import_csv, inspect_csv
from axiom_engine.profiling.basic import profile_parquet
from tests.conftest import FIXTURES

AMOUNTS = [120.50, 80.00, 200.25, 80.00, 15.75, 200.25, 95.00]  # non-null amounts
QUANTITIES = [2, 1, 3, 4, 1, 1, 4]  # non-null quantities
PAIRS = [(120.5, 2), (80, 1), (200.25, 4), (80, 1), (15.75, 1), (200.25, 4)]  # both non-null


def _profile(tmp_path: Path, name: str) -> DatasetProfile:
    ctx = ExecutionContext(tmp_path / "ctx")
    src = FIXTURES / name
    ins = inspect_csv(src, CsvDialect(), ctx)
    cols = [
        ColumnSpec(
            source_index=c.index,
            name=c.suggested_name,
            logical_type=c.suggested_type,
            precision=c.precision,
            scale=c.scale,
        )
        for c in ins.columns
    ]
    outcome, pq, _ = import_csv(
        src, ImportOptions(dialect=ins.dialect, columns=cols), tmp_path / "out", ctx
    )
    env = profile_parquet(
        pq,
        outcome.dataset_schema,
        ProfileConfig(),
        ctx,
        dataset_version_id=None,
        artifact_digest="sha256:test",
    )
    assert env.population.exact is True
    return env.result


def _col(p: DatasetProfile, name: str) -> ColumnProfile:
    return next(c for c in p.columns if c.name == name)


@pytest.fixture
def golden(tmp_path: Path) -> DatasetProfile:
    return _profile(tmp_path, "orders_golden.csv")


def test_dataset_level_counts(golden: DatasetProfile) -> None:
    assert golden.row_count == 8
    assert golden.column_count == 7
    assert golden.duplicate_row_count == 1  # second 1004/C03/East row


def test_null_and_distinct_counts(golden: DatasetProfile) -> None:
    expected = {  # name: (null_count, distinct non-null)
        "order_id": (0, 7),
        "customer_id": (0, 5),
        "region": (1, 5),  # East, North, South, "South, Coastal", Nörd
        "order_date": (0, 6),
        "amount": (1, 5),
        "quantity": (1, 4),
        "is_returned": (0, 2),
    }
    for name, (nulls, distinct) in expected.items():
        col = _col(golden, name)
        assert (col.null_count, col.distinct_count) == (nulls, distinct), name
    assert _col(golden, "amount").null_rate == pytest.approx(1 / 8)


def test_inferred_types(golden: DatasetProfile) -> None:
    types = {c.name: c.logical_type for c in golden.columns}
    assert types == {
        "order_id": LogicalType.INTEGER,
        "customer_id": LogicalType.STRING,
        "region": LogicalType.STRING,
        "order_date": LogicalType.DATE,
        "amount": LogicalType.FLOAT,
        "quantity": LogicalType.INTEGER,
        "is_returned": LogicalType.BOOLEAN,
    }


def test_amount_statistics(golden: DatasetProfile) -> None:
    num = _col(golden, "amount").numeric
    assert num is not None
    assert num.finite_count == 7
    assert num.min == 15.75 and num.max == 200.25
    # mean = 791.75 / 7
    assert num.mean == pytest.approx(791.75 / 7, rel=1e-12)
    assert num.mean == pytest.approx(statistics.fmean(AMOUNTS), rel=1e-12)
    # sample standard deviation (n-1)
    assert num.std == pytest.approx(statistics.stdev(AMOUNTS), rel=1e-12)
    assert num.variance == pytest.approx(statistics.variance(AMOUNTS), rel=1e-12)
    q = {round(v.p, 2): v.value for v in num.quantiles}
    # Type-7 quantiles on sorted [15.75, 80, 80, 95, 120.5, 200.25, 200.25]:
    # p05 h=0.3 -> 15.75 + 0.3*(80-15.75) = 35.025; Q1 h=1.5 -> 80; Q2 = 95;
    # Q3 h=4.5 -> (120.5+200.25)/2 = 160.375; p95 h=5.7 -> 200.25
    assert q[0.05] == pytest.approx(35.025)
    assert q[0.25] == pytest.approx(80.0)
    assert q[0.5] == pytest.approx(95.0)
    assert q[0.75] == pytest.approx(160.375)
    assert q[0.95] == pytest.approx(200.25)
    assert [q[0.25], q[0.5], q[0.75]] == pytest.approx(
        statistics.quantiles(AMOUNTS, n=4, method="inclusive")
    )
    assert num.box is not None
    assert (num.box.outlier_low_count, num.box.outlier_high_count) == (0, 0)
    assert (num.box.whisker_low, num.box.whisker_high) == (15.75, 200.25)
    assert num.histogram is not None
    assert sum(num.histogram.counts) == 7
    assert len(num.histogram.bin_edges) == len(num.histogram.counts) + 1
    assert num.histogram.counts[0] == 1 and num.histogram.counts[-1] == 2


def test_quantity_statistics(golden: DatasetProfile) -> None:
    num = _col(golden, "quantity").numeric
    assert num is not None
    assert num.mean == pytest.approx(16 / 7)
    assert num.std == pytest.approx(statistics.stdev(QUANTITIES))
    assert [v.value for v in num.quantiles[1:4]] == pytest.approx([1.0, 2.0, 3.5])


def test_categorical_and_boolean(golden: DatasetProfile) -> None:
    region = _col(golden, "region").categorical
    assert region is not None
    top = [(v.value, v.count) for v in region.top_values]
    assert top[:2] == [("East", 2), ("North", 2)]  # ties broken by value ascending
    assert ("Nörd", 1) in top and ("South, Coastal", 1) in top
    assert region.other_count == 0
    order_ids = _col(golden, "order_id").categorical
    assert order_ids is not None and order_ids.top_values[0].value == 1004
    flag = _col(golden, "is_returned").boolean
    assert flag is not None and (flag.true_count, flag.false_count) == (2, 6)
    dates = _col(golden, "order_date").temporal
    assert dates is not None and (dates.min, dates.max) == ("2024-01-05", "2024-01-10")


def test_pearson_pairwise_complete(golden: DatasetProfile) -> None:
    assert golden.correlation is not None
    pair = next(p for p in golden.correlation.pairs if {p.x, p.y} == {"amount", "quantity"})
    assert pair.n_pairs == 6
    xs, ys = zip(*PAIRS, strict=True)
    assert pair.r == pytest.approx(statistics.correlation(xs, ys), rel=1e-9)


def test_special_floats_reported_separately(tmp_path: Path) -> None:
    p = _profile(tmp_path, "special_floats.csv")
    x = _col(p, "x").numeric
    assert x is not None
    assert (x.nan_count, x.pos_inf_count, x.neg_inf_count, x.finite_count) == (1, 1, 1, 4)
    assert x.mean == pytest.approx(statistics.fmean([1, 2, 3, 4]))
    assert x.std == pytest.approx(statistics.stdev([1, 2, 3, 4]))
    assert all(v.value is not None and math.isfinite(v.value) for v in x.quantiles)
    assert p.correlation is not None
    pair = p.correlation.pairs[0]
    # finite pairs: (1,10), (3,60), (4,70); (2,null) and the non-finite rows are excluded
    assert pair.n_pairs == 3
    assert pair.r == pytest.approx(statistics.correlation([1, 3, 4], [10, 60, 70]))


def test_constant_column_correlation_undefined(tmp_path: Path) -> None:
    src = tmp_path / "const.csv"
    src.write_text("a,b\n1,5\n2,5\n3,5\n4,5\n", encoding="utf-8")
    ctx = ExecutionContext(tmp_path / "ctx")
    ins = inspect_csv(src, CsvDialect(), ctx)
    cols = [
        ColumnSpec(source_index=i, name=n, logical_type=LogicalType.FLOAT)
        for i, n in enumerate(["a", "b"])
    ]
    outcome, pq, _ = import_csv(
        src, ImportOptions(dialect=ins.dialect, columns=cols), tmp_path / "o", ctx
    )
    env = profile_parquet(
        pq,
        outcome.dataset_schema,
        ProfileConfig(),
        ctx,
        dataset_version_id=None,
        artifact_digest="x",
    )
    assert env.result.correlation is not None
    pair = env.result.correlation.pairs[0]
    assert pair.r is None and pair.undefined_reason == "zero variance in at least one column"
    b = _col(env.result, "b").numeric
    assert b is not None and b.std == 0.0
    assert b.histogram is not None and b.histogram.counts == [4]


def test_empty_dataset_statistics_undefined(tmp_path: Path) -> None:
    src = tmp_path / "header_only.csv"
    src.write_text("a,b\n", encoding="utf-8")
    ctx = ExecutionContext(tmp_path / "ctx")
    cols = [
        ColumnSpec(source_index=0, name="a", logical_type=LogicalType.FLOAT),
        ColumnSpec(source_index=1, name="b", logical_type=LogicalType.STRING),
    ]
    dialect = CsvDialect(delimiter=",", quote='"', has_header=True)
    outcome, pq, _ = import_csv(
        src, ImportOptions(dialect=dialect, columns=cols), tmp_path / "o", ctx
    )
    assert outcome.row_count == 0
    env = profile_parquet(
        pq,
        outcome.dataset_schema,
        ProfileConfig(),
        ctx,
        dataset_version_id=None,
        artifact_digest="x",
    )
    a = _col(env.result, "a")
    assert a.null_rate is None and "null_rate" in a.undefined
    assert a.numeric is not None and a.numeric.mean is None
    assert "mean" in a.numeric.undefined
