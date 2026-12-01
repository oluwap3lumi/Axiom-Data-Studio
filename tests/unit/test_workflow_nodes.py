from __future__ import annotations

from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest

from axiom_engine.contracts.workflow import NodeRunStatus, WorkflowGraph
from axiom_engine.execution.context import ExecutionContext
from axiom_engine.execution.executor import execute_graph
from axiom_engine.execution.planner import validate_graph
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


def validate(env: dict[str, Any], g: WorkflowGraph):  # type: ignore[no-untyped-def]
    def schema_of(v: str):  # type: ignore[no-untyped-def]
        ref = env["resolver"].refs.get(v)
        return ref.dataset_schema if ref else None

    return validate_graph(g, builtin_registry(), schema_of)


def run_single(
    env: dict[str, Any], node_type: str, config: dict[str, Any]
) -> tuple[Any, list[tuple[Any, ...]]]:
    g = graph(
        [
            ("src", "dataset.source", {"dataset_version_id": env["orders"]}),
            ("n", node_type, config),
        ],
        [("src", "table", "n", "table")],
    )
    s = execute_graph(
        g, builtin_registry(), env["resolver"], env["store"], ExecutionContext(env["tmp"] / "r")
    )
    node = s.nodes[-1]
    assert node.status is NodeRunStatus.SUCCEEDED, (node.error_code, node.error_message)
    return node, read_rows(env["store"], node.outputs[0])


def codes(report: Any) -> set[str]:
    return {e.code for e in report.errors}


# --- validation ------------------------------------------------------------------------
def test_valid_graph_infers_schemas(env: dict[str, Any]) -> None:
    g = graph(
        [
            ("o", "dataset.source", {"dataset_version_id": env["orders"]}),
            (
                "d",
                "transform.derive",
                {"column": "unit_price", "expression": "amount / quantity", "unit": "USD"},
            ),
        ],
        [("o", "table", "d", "table")],
    )
    r = validate(env, g)
    assert r.valid and r.order == ["o", "d"]
    col = r.schemas["d"]["table"].columns[-1]
    assert (col.name, col.logical_type.value, col.unit) == ("unit_price", "float", "USD")


@pytest.mark.parametrize(
    ("nodes", "edges", "expected"),
    [
        (
            [
                ("a", "transform.select", {"columns": ["x"]}),
                ("b", "transform.select", {"columns": ["x"]}),
            ],
            [("a", "table", "b", "table"), ("b", "table", "a", "table")],
            "cycle",
        ),
        ([("a", "transform.nope", {})], [], "unknown_node_type"),
        ([("a", "transform.select", {"columns": []})], [], "invalid_config"),
        ([("a", "transform.select", {"columns": ["x"]})], [], "missing_input"),
    ],
)
def test_structural_errors(env: dict[str, Any], nodes: Any, edges: Any, expected: str) -> None:
    assert expected in codes(validate(env, graph(nodes, edges)))


def test_port_type_mismatch_and_duplicate_inputs(env: dict[str, Any]) -> None:
    src = ("o", "dataset.source", {"dataset_version_id": env["orders"]})
    g = graph(
        [src, ("p", "analysis.profile", {}), ("s", "transform.select", {"columns": ["status"]})],
        [("o", "table", "p", "table"), ("p", "profile", "s", "table")],
    )
    assert "port_type_mismatch" in codes(validate(env, g))
    g2 = graph(
        [
            src,
            ("c", "dataset.source", {"dataset_version_id": env["customers"]}),
            ("s", "transform.select", {"columns": ["status"]}),
        ],
        [("o", "table", "s", "table"), ("c", "table", "s", "table")],
    )
    assert "multiple_inputs" in codes(validate(env, g2))


@pytest.mark.parametrize(
    ("node_type", "config", "code"),
    [
        (
            "transform.filter",
            {"predicates": [{"column": "nope", "op": "eq", "value": 1}]},
            "unknown_column",
        ),
        (
            "transform.filter",
            {"predicates": [{"column": "amount", "op": "gt", "value": "lots"}]},
            "invalid_value",
        ),
        (
            "transform.filter",
            {"predicates": [{"column": "quantity", "op": "contains", "value": "1"}]},
            "invalid_operator",
        ),
        (
            "transform.filter",
            {"predicates": [{"column": "order_date", "op": "gt", "value": "05/01/2024"}]},
            "invalid_value",
        ),
        (
            "transform.derive",
            {"column": "x", "expression": "amount + status"},
            "invalid_expression",
        ),
        ("transform.derive", {"column": "amount", "expression": "1"}, "column_exists"),
        (
            "transform.aggregate",
            {"aggregations": [{"fn": "sum", "column": "status", "name": "s"}]},
            "invalid_aggregation",
        ),
        (
            "transform.drop",
            {"columns": ["order_id", "customer_id", "order_date", "amount", "quantity", "status"]},
            "no_columns_left",
        ),
        (
            "transform.rename",
            {"renames": [{"source": "status", "target": "order_id"}]},
            "invalid_output_schema",
        ),
    ],
)
def test_semantic_errors(
    env: dict[str, Any], node_type: str, config: dict[str, Any], code: str
) -> None:
    g = graph(
        [("o", "dataset.source", {"dataset_version_id": env["orders"]}), ("n", node_type, config)],
        [("o", "table", "n", "table")],
    )
    report = validate(env, g)
    assert not report.valid and code in codes(report), report.errors


def test_join_key_type_mismatch_and_unpinned_source(env: dict[str, Any]) -> None:
    g = graph(
        [
            ("o", "dataset.source", {"dataset_version_id": env["orders"]}),
            ("c", "dataset.source", {"dataset_version_id": env["customers"]}),
            (
                "j",
                "transform.join",
                {
                    "how": "inner",
                    "keys": [{"left": "order_id", "right": "customer_id"}],
                    "expect": "one_to_one",
                },
            ),
        ],
        [("o", "table", "j", "left"), ("c", "table", "j", "right")],
    )
    assert "join_key_type_mismatch" in codes(validate(env, g))
    unresolved = graph(
        [("o", "dataset.source", {"version_policy": "latest", "dataset_id": env["orders"]})], []
    )
    assert "dataset_version_not_found" in codes(validate(env, unresolved))


def test_graph_digest_ignores_order_and_layout(env: dict[str, Any]) -> None:
    a = graph(
        [
            ("o", "dataset.source", {"dataset_version_id": env["orders"]}),
            ("s", "transform.select", {"columns": ["status"]}),
        ],
        [("o", "table", "s", "table")],
    )
    b = WorkflowGraph(nodes=list(reversed(a.nodes)), edges=a.edges)
    assert a.digest() == b.digest()
    c = a.model_copy(deep=True)
    c.nodes[1].config["columns"] = ["order_id"]
    assert c.digest() != a.digest()


# --- expression safety ---------------------------------------------------------------------
@pytest.mark.parametrize(
    "expression",
    [
        "__import__('os').system('echo pwned')",
        "amount.__class__",
        "(lambda: 1)()",
        "[x for x in amount]",
        "status[0]",
        "f'{amount}'",
        "eval('1')",
        "open('secrets')",
        "abs(x=amount)",
        "amount ** 2",
        "col(status)",
    ],
)
def test_derive_rejects_unsafe_or_unsupported(env: dict[str, Any], expression: str) -> None:
    g = graph(
        [
            ("o", "dataset.source", {"dataset_version_id": env["orders"]}),
            ("d", "transform.derive", {"column": "x", "expression": expression}),
        ],
        [("o", "table", "d", "table")],
    )
    assert "invalid_expression" in codes(validate(env, g))


def test_derive_currency_exact_division_by_zero_and_units(
    env: dict[str, Any], tmp_path: Path
) -> None:
    _, rows = run_single(
        env,
        "transform.derive",
        {"column": "line_total", "expression": "amount * quantity", "unit": "USD"},
    )
    assert rows[0][-1] == Decimal("241.00")  # 120.50 * 2, exact decimal
    zero = tmp_path / "zero.csv"
    zero.write_text("a,b\n10,2\n5,0\n,1\n", encoding="utf-8")
    from axiom_engine.contracts.schema import LogicalType

    vid = snapshot(
        env["store"],
        env["resolver"],
        zero,
        [("a", LogicalType.INTEGER, None, None), ("b", LogicalType.INTEGER, None, None)],
        tmp_path,
    )
    g = graph(
        [
            ("s", "dataset.source", {"dataset_version_id": vid}),
            ("d", "transform.derive", {"column": "ratio", "expression": "a / b"}),
        ],
        [("s", "table", "d", "table")],
    )
    s = execute_graph(
        g, builtin_registry(), env["resolver"], env["store"], ExecutionContext(tmp_path / "z")
    )
    d = s.nodes[-1]
    assert [r[-1] for r in read_rows(env["store"], d.outputs[0])] == [
        5.0,
        None,
        None,
    ]  # 5/0 -> null, never inf
    assert d.diagnostics["zero_denominator_rows"] == 1 and d.diagnostics["null_results"] == 2
    assert any(w.code == "zero_denominator" for w in d.warnings)
    g2 = graph(
        [
            ("o", "dataset.source", {"dataset_version_id": env["orders"]}),
            ("d", "transform.derive", {"column": "x", "expression": "amount * 2"}),
        ],
        [("o", "table", "d", "table")],
    )
    assert any(w.code == "unit_dropped" for w in validate(env, g2).warnings)


def test_derive_unit_mismatch_rejected(env: dict[str, Any], tmp_path: Path) -> None:
    from axiom_engine.contracts.schema import LogicalType

    p = tmp_path / "u.csv"
    p.write_text("usd,eur\n1,2\n", encoding="utf-8")
    vid = snapshot(
        env["store"],
        env["resolver"],
        p,
        [("usd", LogicalType.FLOAT, None, None), ("eur", LogicalType.FLOAT, None, None)],
        tmp_path,
        units={"usd": "USD", "eur": "EUR"},
    )
    g = graph(
        [
            ("s", "dataset.source", {"dataset_version_id": vid}),
            ("d", "transform.derive", {"column": "t", "expression": "usd + eur"}),
        ],
        [("s", "table", "d", "table")],
    )
    report = validate(env, g)
    assert not report.valid and "different units" in report.errors[0].message


# --- node semantics ----------------------------------------------------------------------------
def test_select_rename_cast_drop(env: dict[str, Any]) -> None:
    _, rows = run_single(env, "transform.select", {"columns": ["status", "order_id"]})
    assert rows[0] == ("paid", 1001)
    node, _ = run_single(
        env, "transform.rename", {"renames": [{"source": "status", "target": "state"}]}
    )
    assert node.outputs[0].dataset_schema.columns[-1].name == "state"
    node, rows = run_single(
        env,
        "transform.cast",
        {"casts": [{"column": "customer_id", "logical_type": "integer"}], "on_error": "null"},
    )
    assert {r[1] for r in rows} == {None} and node.diagnostics["unconvertible_by_column"] == {
        "customer_id": 8
    }
    _, rows = run_single(env, "transform.drop", {"columns": ["status"]})
    assert len(rows[0]) == 5


def test_filter_ops_and_null_semantics(env: dict[str, Any]) -> None:
    _, rows = run_single(
        env,
        "transform.filter",
        {
            "predicates": [
                {"column": "amount", "op": "between", "values": [50, 100]},
                {"column": "order_date", "op": "gte", "value": "2024-02-01"},
            ]
        },
    )
    assert [r[0] for r in rows] == [1005, 1007, 1008]
    _, rows = run_single(
        env,
        "transform.filter",
        {
            "combine": "or",
            "predicates": [
                {"column": "customer_id", "op": "in", "values": ["C04", "C05"]},
                {"column": "status", "op": "starts_with", "value": "ref"},
            ],
        },
    )
    assert [r[0] for r in rows] == [1003, 1006, 1007]


def test_dedupe_sort_missing_union_aggregate(env: dict[str, Any]) -> None:
    node, rows = run_single(env, "transform.deduplicate", {"keys": ["customer_id"], "keep": "last"})
    assert [r[0] for r in rows] == [
        1003,
        1005,
        1006,
        1007,
        1008,
    ]  # last per customer, in original order
    assert node.rows_out == 5
    _, rows = run_single(
        env, "transform.sort", {"keys": [{"column": "amount", "descending": True}]}
    )
    assert [r[0] for r in rows][:3] == [1004, 1001, 1007]
    _, rows = run_single(env, "transform.sort", {"keys": [{"column": "amount"}]})
    assert [r[0] for r in rows if r[3] == Decimal("80.00")] == [1002, 1005]  # stable ties
    _, rows = run_single(
        env,
        "transform.aggregate",
        {
            "aggregations": [
                {"fn": "sum", "column": "amount", "name": "total"},
                {"fn": "mean", "column": "quantity", "name": "q"},
                {"fn": "count_distinct", "column": "customer_id", "name": "customers"},
                {"fn": "median", "column": "amount", "name": "med"},
            ]
        },
    )
    # total = 696.75; mean quantity = 19/8 = 2.375;
    # median of 15.75,45.25,60,80,80,95,120.5,200.25 = 80
    assert rows == [(Decimal("696.75"), 2.375, 5, 80.0)]


def test_missing_fill_and_drop(env: dict[str, Any], tmp_path: Path) -> None:
    from axiom_engine.contracts.schema import LogicalType

    p = tmp_path / "m.csv"
    p.write_text("k,v,n\na,1.0,1\nb,,2\nc,3.0,\nd,nan,4\n", encoding="utf-8")
    vid = snapshot(
        env["store"],
        env["resolver"],
        p,
        [
            ("k", LogicalType.STRING, None, None),
            ("v", LogicalType.FLOAT, None, None),
            ("n", LogicalType.INTEGER, None, None),
        ],
        tmp_path,
    )

    def run_cfg(cfg: dict[str, Any]) -> tuple[Any, list[tuple[Any, ...]]]:
        g = graph(
            [("s", "dataset.source", {"dataset_version_id": vid}), ("m", "transform.missing", cfg)],
            [("s", "table", "m", "table")],
        )
        s = execute_graph(
            g, builtin_registry(), env["resolver"], env["store"], ExecutionContext(tmp_path / "m")
        )
        return s.nodes[-1], read_rows(env["store"], s.nodes[-1].outputs[0])

    node, rows = run_cfg({"action": "fill_mean", "columns": ["v"]})
    assert rows[1][1] == 2.0 and node.diagnostics["fill_value_by_column"] == {
        "v": "2.0"
    }  # mean of finite 1,3
    _, rows = run_cfg({"action": "fill_median", "columns": ["n"]})
    assert rows[2][2] == 2  # lower median of 1,2,4 = 2 (observed value)
    node, rows = run_cfg({"action": "drop_rows", "columns": ["v", "n"]})
    assert [r[0] for r in rows] == ["a", "d"] and node.diagnostics["rows_dropped"] == 2
    node, rows = run_cfg({"action": "fill_value", "columns": ["v"], "value": 0})
    assert [r[1] for r in rows][:3] == [1.0, 0.0, 3.0] and node.diagnostics["filled_by_column"] == {
        "v": 1
    }


def test_union_and_semi_anti_join(env: dict[str, Any]) -> None:
    g = graph(
        [
            ("o", "dataset.source", {"dataset_version_id": env["orders"]}),
            ("c", "dataset.source", {"dataset_version_id": env["customers"]}),
            (
                "a",
                "transform.filter",
                {"predicates": [{"column": "status", "op": "eq", "value": "refunded"}]},
            ),
            ("u", "transform.union", {}),
            (
                "anti",
                "transform.join",
                {
                    "how": "anti",
                    "keys": [{"left": "customer_id", "right": "customer_id"}],
                    "expect": "many_to_one",
                },
            ),
        ],
        [
            ("o", "table", "a", "table"),
            ("a", "table", "u", "top"),
            ("o", "table", "u", "bottom"),
            ("o", "table", "anti", "left"),
            ("c", "table", "anti", "right"),
        ],
    )
    s = execute_graph(
        g, builtin_registry(), env["resolver"], env["store"], ExecutionContext(env["tmp"] / "u")
    )
    nodes = {n.node_id: n for n in s.nodes}
    union_rows = read_rows(env["store"], nodes["u"].outputs[0])
    assert [r[0] for r in union_rows] == [1003, 1001, 1002, 1003, 1004, 1005, 1006, 1007, 1008]
    assert [r[0] for r in read_rows(env["store"], nodes["anti"].outputs[0])] == [
        1007
    ]  # unknown customer


def test_schemas_inferred_for_valid_nodes_while_others_are_incomplete(env: dict[str, Any]) -> None:
    """The editor needs column choices mid-edit: one broken node must not hide all schemas."""
    g = graph(
        [
            ("o", "dataset.source", {"dataset_version_id": env["orders"]}),
            (
                "f",
                "transform.filter",
                {"predicates": [{"column": "status", "op": "eq", "value": "paid"}]},
            ),
            ("j", "transform.join", {}),  # incomplete config
            ("after_j", "transform.select", {"columns": ["status"]}),
        ],
        [("o", "table", "f", "table"), ("f", "table", "j", "left")],
    )
    report = validate(env, g)
    assert not report.valid
    assert {"o", "f"} <= set(report.schemas)  # inferred despite the broken join
    assert "j" not in report.schemas and "after_j" not in report.schemas
    assert {e.node_id for e in report.errors} >= {"j", "after_j"}
