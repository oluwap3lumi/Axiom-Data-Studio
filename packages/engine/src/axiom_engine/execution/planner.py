"""Graph validation and planning.

Checks (in order): unique node ids, known node type/version, valid config, edges reference
existing nodes and ports, compatible port types, at most one edge per input port, required
inputs connected, acyclic graph; then schema inference in deterministic topological order
(which validates column references, types and source dataset versions).
"""

from __future__ import annotations

import heapq
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from axiom_engine.contracts.schema import DatasetSchema
from axiom_engine.contracts.workflow import (
    EdgeSpec,
    NodeSpec,
    ValidationIssue,
    ValidationReport,
    WorkflowGraph,
)
from axiom_engine.errors import EngineError
from axiom_engine.execution.registry import NodeDefinition, NodeError, NodeRegistry

SOURCE_TYPE = "dataset.source"
SchemaLookup = Callable[[str], DatasetSchema | None]


@dataclass
class Plan:
    graph: WorkflowGraph
    order: list[str]
    nodes: dict[str, NodeSpec]
    definitions: dict[str, NodeDefinition]
    configs: dict[str, Any]
    incoming: dict[str, dict[str, EdgeSpec]] = field(default_factory=dict)
    schemas: dict[str, dict[str, DatasetSchema]] = field(default_factory=dict)

    def descendants(self, node_id: str) -> set[str]:
        children: dict[str, set[str]] = {}
        for e in self.graph.edges:
            children.setdefault(e.from_node, set()).add(e.to_node)
        seen: set[str] = set()
        stack = [node_id]
        while stack:
            for child in children.get(stack.pop(), set()):
                if child not in seen:
                    seen.add(child)
                    stack.append(child)
        return seen


def _toposort(node_ids: list[str], edges: list[EdgeSpec]) -> tuple[list[str], set[str]]:
    """Kahn's algorithm with a min-heap for a deterministic order. Returns (order, cyclic)."""
    indeg = dict.fromkeys(node_ids, 0)
    children: dict[str, list[str]] = {n: [] for n in node_ids}
    for e in edges:
        indeg[e.to_node] += 1
        children[e.from_node].append(e.to_node)
    heap = [n for n, d in indeg.items() if d == 0]
    heapq.heapify(heap)
    order: list[str] = []
    while heap:
        n = heapq.heappop(heap)
        order.append(n)
        for c in children[n]:
            indeg[c] -= 1
            if indeg[c] == 0:
                heapq.heappush(heap, c)
    return order, {n for n, d in indeg.items() if d > 0}


def plan_graph(
    graph: WorkflowGraph, registry: NodeRegistry, schema_of: SchemaLookup
) -> tuple[Plan | None, ValidationReport]:
    errors: list[ValidationIssue] = []
    warnings: list[ValidationIssue] = []
    nodes: dict[str, NodeSpec] = {}
    defs: dict[str, NodeDefinition] = {}
    configs: dict[str, Any] = {}

    for node in graph.nodes:
        if node.id in nodes:
            errors.append(
                ValidationIssue(
                    code="duplicate_node_id",
                    message=f"Duplicate node id '{node.id}'.",
                    node_id=node.id,
                )
            )
            continue
        nodes[node.id] = node
        definition = registry.get(node.type, node.version)
        if definition is None:
            errors.append(
                ValidationIssue(
                    code="unknown_node_type",
                    message=f"Unknown node type {node.type} v{node.version}.",
                    node_id=node.id,
                )
            )
            continue
        defs[node.id] = definition
        try:
            configs[node.id] = definition.parse(dict(node.config))
        except NodeError as exc:
            errors.append(
                ValidationIssue(
                    code=exc.code, message=exc.message, node_id=node.id, field=exc.field
                )
            )

    incoming: dict[str, dict[str, EdgeSpec]] = {n: {} for n in nodes}
    for e in graph.edges:
        if e.from_node not in nodes or e.to_node not in nodes:
            errors.append(
                ValidationIssue(
                    code="unknown_edge_node",
                    message="An edge references a missing node.",
                    node_id=e.to_node if e.to_node in nodes else e.from_node,
                )
            )
            continue
        if e.from_node == e.to_node:
            errors.append(
                ValidationIssue(
                    code="cycle", message="A node cannot connect to itself.", node_id=e.to_node
                )
            )
            continue
        src_def, dst_def = defs.get(e.from_node), defs.get(e.to_node)
        if src_def is None or dst_def is None:
            continue
        out_port = next((p for p in src_def.outputs if p.name == e.from_port), None)
        in_port = next((p for p in dst_def.inputs if p.name == e.to_port), None)
        if out_port is None or in_port is None:
            errors.append(
                ValidationIssue(
                    code="unknown_port",
                    message=(
                        f"Port '{e.from_port if out_port is None else e.to_port}' does not exist."
                    ),
                    node_id=e.from_node if out_port is None else e.to_node,
                )
            )
            continue
        if out_port.port_type is not in_port.port_type:
            errors.append(
                ValidationIssue(
                    code="port_type_mismatch",
                    message=(
                        f"Cannot connect {out_port.port_type.value} output to "
                        f"{in_port.port_type.value} input."
                    ),
                    node_id=e.to_node,
                    field=e.to_port,
                )
            )
            continue
        if e.to_port in incoming[e.to_node]:
            errors.append(
                ValidationIssue(
                    code="multiple_inputs",
                    message=f"Input '{e.to_port}' has more than one connection.",
                    node_id=e.to_node,
                    field=e.to_port,
                )
            )
            continue
        incoming[e.to_node][e.to_port] = e

    for node_id, definition in defs.items():
        for port in definition.inputs:
            if port.required and port.name not in incoming[node_id]:
                errors.append(
                    ValidationIssue(
                        code="missing_input",
                        message=f"Required input '{port.name}' is not connected.",
                        node_id=node_id,
                        field=port.name,
                    )
                )

    valid_edges = [e for ins in incoming.values() for e in ins.values()]
    order, cyclic = _toposort(sorted(nodes), valid_edges)
    for node_id in sorted(cyclic):
        errors.append(
            ValidationIssue(code="cycle", message="The node is part of a cycle.", node_id=node_id)
        )

    digest = graph.digest()
    if not nodes:
        errors.append(ValidationIssue(code="empty_graph", message="The workflow has no nodes."))
    if cyclic or not nodes:
        return None, ValidationReport(
            valid=False,
            graph_digest=digest,
            errors=errors,
            warnings=warnings,
            order=[] if cyclic else order,
        )

    # Infer schemas for every node that can be inferred, even while other nodes are still
    # incomplete (the editor needs column choices mid-edit). Nodes with their own errors,
    # and their descendants, are skipped; the report stays invalid if any error exists.
    schemas: dict[str, dict[str, DatasetSchema]] = {}
    failed: set[str] = {e.node_id for e in errors if e.node_id} | (set(nodes) - set(defs))
    for node_id in order:
        ins = incoming[node_id]
        if (
            node_id in failed
            or node_id not in configs
            or any(e.from_node in failed for e in ins.values())
        ):
            failed.add(node_id)
            continue
        definition = defs[node_id]
        input_schemas = {
            port: schemas[e.from_node][e.from_port]
            for port, e in ins.items()
            if e.from_port in schemas.get(e.from_node, {})
        }
        try:
            if definition.type == SOURCE_TYPE:
                version_id = str(getattr(configs[node_id], "dataset_version_id", "") or "")
                found = schema_of(version_id) if version_id else None
                if found is None:
                    raise NodeError(
                        "dataset_version_not_found",
                        "The source dataset version is not available.",
                        field="dataset_version_id",
                    )
                input_schemas = {"__source__": found}
            result = definition.infer(configs[node_id], input_schemas)
        except NodeError as exc:
            errors.append(
                ValidationIssue(
                    code=exc.code, message=exc.message, node_id=node_id, field=exc.field
                )
            )
            failed.add(node_id)
            continue
        except EngineError as exc:
            errors.append(ValidationIssue(code=exc.code, message=exc.message, node_id=node_id))
            failed.add(node_id)
            continue
        schemas[node_id] = result.outputs
        warnings.extend(
            ValidationIssue(code=w.code, message=w.message, node_id=node_id, field=w.column)
            for w in result.warnings
        )

    report = ValidationReport(
        valid=not errors,
        graph_digest=digest,
        errors=errors,
        warnings=warnings,
        order=order,
        schemas=schemas,
    )
    if errors:
        return None, report
    return Plan(
        graph=graph,
        order=order,
        nodes=nodes,
        definitions=defs,
        configs=configs,
        incoming=incoming,
        schemas=schemas,
    ), report


def validate_graph(
    graph: WorkflowGraph, registry: NodeRegistry, schema_of: SchemaLookup
) -> ValidationReport:
    return plan_graph(graph, registry, schema_of)[1]
