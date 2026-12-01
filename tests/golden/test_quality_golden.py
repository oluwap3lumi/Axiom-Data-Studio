"""Golden tests for quality.basic v1 on tests/fixtures/orders_golden.csv.

Fixture rows (1-based snapshot row: order_id, customer, region, date, amount, qty, returned):
 1: 1001 C01 North          2024-01-05 120.50 2 false
 2: 1002 C02 South          2024-01-06  80.00 1 false
 3: 1003 C01 North          2024-01-06   null 3 true
 4: 1004 C03 East           2024-01-07 200.25 4 false
 5: 1005 C02 "South, Coastal" 2024-01-08 80.00 1 false
 6: 1006 C04 null           2024-01-09  15.75 1 true
 7: 1004 C03 East           2024-01-07 200.25 4 false   (exact duplicate of row 4)
 8: 1008 C05 Nörd           2024-01-10  95.00 null false
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from axiom_engine.contracts.ingestion import ColumnSpec, CsvDialect, ImportOptions
from axiom_engine.contracts.quality import QualityConfig, QualityRule, RuleResult, RuleStatus
from axiom_engine.contracts.schema import DatasetSchema, LogicalType
from axiom_engine.errors import EngineError
from axiom_engine.execution.context import ExecutionContext
from axiom_engine.ingestion.csv import import_csv, inspect_csv
from axiom_engine.quality.basic import check_quality
from tests.conftest import FIXTURES


@pytest.fixture
def snapshot(tmp_path: Path) -> tuple[Path, DatasetSchema, ExecutionContext]:
    ctx = ExecutionContext(tmp_path / "ctx")
    src = FIXTURES / "orders_golden.csv"
    ins = inspect_csv(src, CsvDialect(), ctx)
    cols = [
        ColumnSpec(source_index=c.index, name=c.suggested_name, logical_type=c.suggested_type)
        for c in ins.columns
    ]
    outcome, pq, _ = import_csv(
        src, ImportOptions(dialect=ins.dialect, columns=cols), tmp_path / "o", ctx
    )
    return pq, outcome.dataset_schema, ctx


def _run(
    snap: tuple[Path, DatasetSchema, ExecutionContext],
    rules: list[dict[str, Any]],
    rejected: int = 0,
) -> dict[str, RuleResult]:
    pq, schema, ctx = snap
    config = QualityConfig(rules=[QualityRule.model_validate(r) for r in rules])
    env = check_quality(
        pq,
        schema,
        config,
        ctx,
        rejected_line_count=rejected,
        dataset_version_id=None,
        artifact_digest="x",
    )
    assert env.result.row_count == 8
    return {r.rule_id: r for r in env.result.results}


def _rows(r: RuleResult) -> list[int | None]:
    return [e.row_number for e in r.evidence]


def test_not_null_and_threshold(snapshot: Any) -> None:
    res = _run(
        snapshot,
        [
            {"id": "amount_present", "kind": "not_null", "columns": ["amount"]},
            {
                "id": "amount_mostly",
                "kind": "not_null",
                "columns": ["amount"],
                "max_failure_rate": 0.2,
            },
            {"id": "id_present", "kind": "not_null", "columns": ["order_id"]},
        ],
    )
    r = res["amount_present"]
    assert (r.n_evaluated, r.n_failed, r.failure_rate, r.status) == (8, 1, 0.125, RuleStatus.FAILED)
    assert _rows(r) == [3]
    assert res["amount_mostly"].status is RuleStatus.PASSED  # 0.125 <= 0.2
    assert res["id_present"].status is RuleStatus.PASSED and res["id_present"].evidence == []


def test_unique_single_and_composite(snapshot: Any) -> None:
    res = _run(
        snapshot,
        [
            {"id": "u1", "kind": "unique", "columns": ["order_id"]},
            {"id": "u2", "kind": "unique", "columns": ["order_id", "customer_id"]},
            {"id": "u3", "kind": "unique", "columns": ["region"]},
        ],
    )
    for key in ("u1", "u2"):
        r = res[key]
        assert (r.n_evaluated, r.n_failed) == (8, 2), key
        assert r.details == {"duplicate_key_groups": 1, "excess_rows": 1}
        assert _rows(r) == [4, 7]
    # region: null row 6 excluded; North (1,3) and East (4,7) duplicated -> 4 rows, 2 groups
    r3 = res["u3"]
    assert (r3.n_evaluated, r3.n_excluded, r3.n_failed) == (7, 1, 4)
    assert r3.details["duplicate_key_groups"] == 2
    assert _rows(r3) == [4, 7, 1, 3]  # ordered by key (East < North), then row


def test_range_numeric_and_temporal(snapshot: Any) -> None:
    res = _run(
        snapshot,
        [
            {"id": "amt", "kind": "range", "columns": ["amount"], "min": 0, "max": 150},
            {
                "id": "amt_open",
                "kind": "range",
                "columns": ["amount"],
                "min": 15.75,
                "max": 200.25,
                "inclusive": False,
            },
            {
                "id": "dates",
                "kind": "range",
                "columns": ["order_date"],
                "min": "2024-01-06",
                "max": "2024-01-09",
            },
            {"id": "qty_floor", "kind": "range", "columns": ["quantity"], "min": 1},
        ],
    )
    amt = res["amt"]
    assert (amt.n_evaluated, amt.n_excluded, amt.n_failed) == (7, 1, 2)  # 200.25 x2
    assert _rows(amt) == [4, 7]
    assert res["amt_open"].n_failed == 3  # 15.75 and 200.25 x2 on open bounds
    dates = res["dates"]
    assert (dates.n_evaluated, dates.n_failed) == (8, 2) and _rows(dates) == [1, 8]
    assert res["qty_floor"].status is RuleStatus.PASSED


def test_allowed_values(snapshot: Any) -> None:
    res = _run(
        snapshot,
        [
            {
                "id": "regions",
                "kind": "allowed_values",
                "columns": ["region"],
                "allowed": ["North", "South", "East"],
            },
            {
                "id": "not_returned",
                "kind": "allowed_values",
                "columns": ["is_returned"],
                "allowed": ["false"],
            },
        ],
    )
    r = res["regions"]
    assert (r.n_evaluated, r.n_failed) == (7, 2) and _rows(r) == [5, 8]
    assert {e.values["region"] for e in r.evidence} == {"South, Coastal", "Nörd"}
    assert res["not_returned"].n_failed == 2


def test_import_type_conformance_reported(snapshot: Any) -> None:
    res = _run(snapshot, [], rejected=3)
    r = res["import_type_conformance"]
    assert (r.n_evaluated, r.n_failed, r.status) == (11, 3, RuleStatus.FAILED)
    assert _run(snapshot, [])["import_type_conformance"].status is RuleStatus.PASSED


@pytest.mark.parametrize(
    "rule",
    [
        {"id": "x", "kind": "not_null", "columns": ["missing"]},
        {"id": "x", "kind": "range", "columns": ["region"], "min": 1},
        {"id": "x", "kind": "range", "columns": ["order_date"], "min": "05/01/2024"},
        {"id": "x", "kind": "range", "columns": ["amount"], "max": "lots"},
        {"id": "x", "kind": "allowed_values", "columns": ["amount"], "allowed": ["1"]},
    ],
)
def test_invalid_rules_rejected(snapshot: Any, rule: dict[str, Any]) -> None:
    with pytest.raises(EngineError) as err:
        _run(snapshot, [rule])
    assert err.value.code == "invalid_rule"


def test_rule_shape_validation() -> None:
    bad: list[dict[str, Any]] = [
        {"id": "x", "kind": "not_null", "columns": ["a", "b"]},
        {"id": "x", "kind": "range", "columns": ["a"]},
        {"id": "x", "kind": "allowed_values", "columns": ["a"]},
        {"id": "bad id!", "kind": "not_null", "columns": ["a"]},
    ]
    for rule in bad:
        with pytest.raises(ValueError):
            QualityRule.model_validate(rule)
    with pytest.raises(ValueError):
        QualityConfig(rules=[QualityRule(id="a", kind="not_null", columns=["x"])] * 2)  # type: ignore[arg-type]


def test_empty_snapshot_not_evaluated(tmp_path: Path) -> None:
    src = tmp_path / "e.csv"
    src.write_text("a\n", encoding="utf-8")
    ctx = ExecutionContext(tmp_path / "ctx")
    opts = ImportOptions(
        dialect=CsvDialect(delimiter=",", quote='"', has_header=True),
        columns=[ColumnSpec(source_index=0, name="a", logical_type=LogicalType.INTEGER)],
    )
    outcome, pq, _ = import_csv(src, opts, tmp_path / "o", ctx)
    env = check_quality(
        pq,
        outcome.dataset_schema,
        QualityConfig(rules=[QualityRule(id="nn", kind="not_null", columns=["a"])]),  # type: ignore[arg-type]
        ctx,
        rejected_line_count=0,
        dataset_version_id=None,
        artifact_digest="x",
    )
    nn = next(r for r in env.result.results if r.rule_id == "nn")
    assert nn.status is RuleStatus.NOT_EVALUATED and nn.failure_rate is None
    assert nn.undefined_reason == "no evaluable rows"
