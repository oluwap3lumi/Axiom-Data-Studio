"""P2 gate (engine): orders ⋈ customers → quality gate → aggregate → sort → export.

Expected values are hand-computed from tests/fixtures/orders.csv and customers.csv:
paid orders only; Retail = 120.50 + 200.25 + 15.75 + 60.00 = 396.50 (4 orders),
Wholesale = 80.00 + 80.00 = 160.00 (2 orders), unmatched customer C05 = 95.00 (1 order).
"""

from __future__ import annotations

import csv
import io
import json
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest

from axiom_engine.contracts.workflow import NodeRunStatus, WorkflowGraph
from axiom_engine.execution.context import ExecutionContext
from axiom_engine.execution.executor import ExecutionHooks, FileNodeCache, execute_graph
from axiom_engine.nodes import builtin_registry
from axiom_engine.storage.local import LocalArtifactStore
from tests.conftest import FIXTURES
from tests.workflow_helpers import (
    CUSTOMER_TYPES,
    ORDERS_TYPES,
    MemResolver,
    graph,
    read_rows,
    snapshot,
)


@pytest.fixture
def env(tmp_path: Path) -> dict[str, Any]:
    store = LocalArtifactStore(tmp_path / "ws")
    resolver = MemResolver()
    orders = snapshot(
        store, resolver, FIXTURES / "orders.csv", ORDERS_TYPES, tmp_path, units={"amount": "USD"}
    )
    customers = snapshot(store, resolver, FIXTURES / "customers.csv", CUSTOMER_TYPES, tmp_path)
    return {
        "store": store,
        "resolver": resolver,
        "orders": orders,
        "customers": customers,
        "tmp": tmp_path,
    }


def revenue_graph(orders: str, customers: str, *, expect: str = "many_to_one") -> WorkflowGraph:
    return graph(
        [
            ("orders", "dataset.source", {"dataset_version_id": orders}),
            ("customers", "dataset.source", {"dataset_version_id": customers}),
            (
                "paid",
                "transform.filter",
                {"predicates": [{"column": "status", "op": "eq", "value": "paid"}]},
            ),
            (
                "joined",
                "transform.join",
                {
                    "how": "left",
                    "keys": [{"left": "customer_id", "right": "customer_id"}],
                    "expect": expect,
                },
            ),
            (
                "gate",
                "quality.validate",
                {
                    "rules": [
                        {
                            "id": "amount_non_negative",
                            "kind": "range",
                            "columns": ["amount"],
                            "min": 0,
                        },
                        {"id": "order_unique", "kind": "unique", "columns": ["order_id"]},
                    ]
                },
            ),
            (
                "by_segment",
                "transform.aggregate",
                {
                    "group_by": ["segment"],
                    "aggregations": [
                        {"fn": "sum", "column": "amount", "name": "revenue"},
                        {"fn": "count_rows", "name": "orders"},
                    ],
                },
            ),
            ("ranked", "transform.sort", {"keys": [{"column": "revenue", "descending": True}]}),
            ("export", "export.file", {"format": "csv"}),
        ],
        [
            ("orders", "table", "paid", "table"),
            ("paid", "table", "joined", "left"),
            ("customers", "table", "joined", "right"),
            ("joined", "table", "gate", "table"),
            ("gate", "table", "by_segment", "table"),
            ("by_segment", "table", "ranked", "table"),
            ("ranked", "table", "export", "table"),
        ],
    )


def run(env: dict[str, Any], g: WorkflowGraph, **kw: Any):  # type: ignore[no-untyped-def]
    ctx = kw.pop("ctx", None) or ExecutionContext(env["tmp"] / "run")
    return execute_graph(g, builtin_registry(), env["resolver"], env["store"], ctx, **kw)


def test_revenue_by_segment_matches_hand_computed_totals(env: dict[str, Any]) -> None:
    summary = run(env, revenue_graph(env["orders"], env["customers"]))
    assert summary.status is NodeRunStatus.SUCCEEDED, [
        (n.node_id, n.error_message) for n in summary.nodes
    ]
    nodes = {n.node_id: n for n in summary.nodes}
    ranked = next(o for o in nodes["ranked"].outputs if o.port == "table")
    assert read_rows(env["store"], ranked) == [
        ("Retail", Decimal("396.50"), 4),
        ("Wholesale", Decimal("160.00"), 2),
        (None, Decimal("95.00"), 1),
    ]
    # exact currency type and unit carried through the aggregate
    revenue = next(c for c in ranked.dataset_schema.columns if c.name == "revenue")  # type: ignore[union-attr]
    assert (revenue.logical_type.value, revenue.scale, revenue.unit) == ("decimal", 2, "USD")
    j = nodes["joined"].diagnostics
    assert (j["left_rows"], j["left_rows_unmatched"], j["right_rows_unmatched"]) == (7, 1, 0)
    assert j["actual_cardinality"] == "many_to_one"
    assert nodes["paid"].diagnostics["rows_removed"] == 1
    export = nodes["export"].outputs[0]
    text = env["store"].resolve(export.locator).read_text(encoding="utf-8")
    assert list(csv.reader(io.StringIO(text))) == [
        ["segment", "revenue", "orders"],
        ["Retail", "396.50", "4"],
        ["Wholesale", "160.00", "2"],
        ["", "95.00", "1"],
    ]


def test_cache_replay_and_invalidation(env: dict[str, Any]) -> None:
    cache = FileNodeCache(env["tmp"] / "cache")
    g = revenue_graph(env["orders"], env["customers"])
    first = run(env, g, cache=cache)
    second = run(env, g, cache=cache)
    hits = {n.node_id: n.cache_hit for n in second.nodes}
    assert hits["paid"] and hits["joined"] and hits["by_segment"] and hits["ranked"]
    assert not hits["export"]  # side-effect nodes are never cached
    assert not hits["orders"]  # sources do no work
    digests = lambda s: {n.node_id: [o.digest for o in n.outputs] for n in s.nodes}  # noqa: E731
    assert digests(first) == digests(second)
    # changing upstream config invalidates everything downstream of it
    changed = g.model_copy(deep=True)
    next(n for n in changed.nodes if n.id == "paid").config["predicates"] = [
        {"column": "status", "op": "in", "values": ["paid", "refunded"]}
    ]
    third = run(env, changed, cache=cache)
    hits3 = {n.node_id: n.cache_hit for n in third.nodes}
    assert not hits3["paid"] and not hits3["joined"] and not hits3["by_segment"]


def test_outputs_are_deterministic_without_cache(env: dict[str, Any]) -> None:
    g = revenue_graph(env["orders"], env["customers"])
    a, b = run(env, g), run(env, g)
    for na, nb in zip(a.nodes, b.nodes, strict=True):
        if na.node_id != "export":
            assert [o.digest for o in na.outputs] == [o.digest for o in nb.outputs], na.node_id


def test_duplicate_lookup_key_violates_expected_cardinality(
    env: dict[str, Any], tmp_path: Path
) -> None:
    dup = tmp_path / "customers_dup.csv"
    dup.write_text(
        (FIXTURES / "customers.csv").read_text(encoding="utf-8")
        + "C01,Ada (duplicate),Retail,NG\n",
        encoding="utf-8",
    )
    customers = snapshot(env["store"], env["resolver"], dup, CUSTOMER_TYPES, tmp_path)
    summary = run(env, revenue_graph(env["orders"], customers))
    nodes = {n.node_id: n for n in summary.nodes}
    assert summary.status is NodeRunStatus.FAILED
    joined = nodes["joined"]
    # paid orders: C02/C03 repeat on the left (allowed by many_to_one); C01 repeats on the
    # right (not allowed). No key repeats on both sides, so this is not a many-to-many fan-out.
    assert joined.error_code == "join_cardinality_violation"
    assert joined.error_details["matching_keys_duplicated_right"] == 1
    assert joined.error_details["matching_keys_many_to_many"] == 0
    assert "repeat on the right" in (joined.error_message or "")
    for downstream in ("gate", "by_segment", "ranked", "export"):
        assert nodes[downstream].status is NodeRunStatus.SKIPPED
        assert nodes[downstream].error_code == "upstream_failed"


def test_unintended_many_to_many_is_detected(env: dict[str, Any], tmp_path: Path) -> None:
    dup = tmp_path / "customers_dup.csv"
    dup.write_text(
        (FIXTURES / "customers.csv").read_text(encoding="utf-8")
        + "C01,Ada (duplicate),Retail,NG\n",
        encoding="utf-8",
    )
    customers = snapshot(env["store"], env["resolver"], dup, CUSTOMER_TYPES, tmp_path)

    def join_graph(expect: str) -> WorkflowGraph:
        # all orders (C01 has 2 orders incl. the refund) joined to customers (C01 twice)
        return graph(
            [
                ("orders", "dataset.source", {"dataset_version_id": env["orders"]}),
                ("customers", "dataset.source", {"dataset_version_id": customers}),
                (
                    "joined",
                    "transform.join",
                    {
                        "how": "inner",
                        "keys": [{"left": "customer_id", "right": "customer_id"}],
                        "expect": expect,
                    },
                ),
            ],
            [("orders", "table", "joined", "left"), ("customers", "table", "joined", "right")],
        )

    bad = {n.node_id: n for n in run(env, join_graph("many_to_one")).nodes}["joined"]
    assert bad.error_code == "join_many_to_many"
    assert bad.error_details["matching_keys_many_to_many"] == 1
    # declaring many-to-many explicitly runs: 7 matched orders, C01's 2 orders x 2 customers
    ok = {n.node_id: n for n in run(env, join_graph("many_to_many")).nodes}["joined"]
    assert ok.status is NodeRunStatus.SUCCEEDED and ok.rows_out == 9
    assert ok.diagnostics["matched_pairs"] == 9


def test_fail_fast_skips_independent_branches(env: dict[str, Any]) -> None:
    g = graph(
        [
            ("orders", "dataset.source", {"dataset_version_id": env["orders"]}),
            (
                "bad_cast",
                "transform.cast",
                {"casts": [{"column": "status", "logical_type": "integer"}]},
            ),
            ("after_bad", "transform.select", {"columns": ["status"]}),
            ("z_other", "transform.select", {"columns": ["order_id"]}),
        ],
        [
            ("orders", "table", "bad_cast", "table"),
            ("bad_cast", "table", "after_bad", "table"),
            ("orders", "table", "z_other", "table"),
        ],
    )
    summary = run(env, g)
    nodes = {n.node_id: n for n in summary.nodes}
    assert (
        nodes["bad_cast"].status is NodeRunStatus.FAILED
        and nodes["bad_cast"].error_code == "cast_failed"
    )
    assert nodes["bad_cast"].error_details == {"failures_by_column": {"status": 8}}
    assert nodes["after_bad"].error_code == "upstream_failed"
    assert (
        nodes["z_other"].status is NodeRunStatus.SKIPPED
        and nodes["z_other"].error_code == "run_stopped"
    )


def test_quality_gate_stop_keeps_report_and_skips_downstream(env: dict[str, Any]) -> None:
    g = graph(
        [
            ("orders", "dataset.source", {"dataset_version_id": env["orders"]}),
            (
                "gate",
                "quality.validate",
                {
                    "rules": [
                        {"id": "small_orders", "kind": "range", "columns": ["amount"], "max": 100},
                    ]
                },
            ),
            ("next", "transform.select", {"columns": ["order_id"]}),
        ],
        [("orders", "table", "gate", "table"), ("gate", "table", "next", "table")],
    )
    nodes = {n.node_id: n for n in run(env, g).nodes}
    gate = nodes["gate"]
    assert gate.status is NodeRunStatus.FAILED and gate.error_code == "quality_gate_failed"
    report = next(o for o in gate.outputs if o.port == "report")
    # amounts above 100: order 1001 (120.50) and 1004 (200.25)
    data = json.loads(env["store"].resolve(report.locator).read_text(encoding="utf-8"))
    rule = data["result"]["results"][0]
    assert (rule["n_failed"], [e["row_number"] for e in rule["evidence"]]) == (2, [1, 4])
    assert nodes["next"].status is NodeRunStatus.SKIPPED


def test_cancellation_before_and_during_run(env: dict[str, Any]) -> None:
    g = revenue_graph(env["orders"], env["customers"])
    ctx = ExecutionContext(env["tmp"] / "c1")
    ctx.cancel()
    s = run(env, g, ctx=ctx)
    assert s.status is NodeRunStatus.CANCELLED and {n.status for n in s.nodes} == {
        NodeRunStatus.CANCELLED
    }

    ctx2 = ExecutionContext(env["tmp"] / "c2")

    def cancel_after_join(rec: Any) -> None:
        if rec.node_id == "joined":
            ctx2.cancel()

    s2 = run(env, g, ctx=ctx2, hooks=ExecutionHooks(on_node_finish=cancel_after_join))
    by = {n.node_id: n.status for n in s2.nodes}
    assert by["joined"] is NodeRunStatus.SUCCEEDED  # committed work stays
    assert by["by_segment"] is NodeRunStatus.CANCELLED and by["export"] is NodeRunStatus.CANCELLED
    assert s2.status is NodeRunStatus.CANCELLED
