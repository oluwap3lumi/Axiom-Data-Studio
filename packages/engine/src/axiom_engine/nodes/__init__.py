"""Built-in node definitions and the default registry (built-in nodes only)."""

from __future__ import annotations

from functools import lru_cache

from axiom_engine.execution.registry import NodeRegistry
from axiom_engine.nodes.analysis import stat_node
from axiom_engine.nodes.columns import CastNode, DropNode, RenameNode, SelectNode, SourceNode
from axiom_engine.nodes.combine import JoinNode, UnionNode
from axiom_engine.nodes.rows import DedupeNode, FilterNode, MissingNode, SortNode
from axiom_engine.nodes.shape import AggregateNode, DeriveNode
from axiom_engine.nodes.sinks import ExportNode, ProfileNode, ValidateNode

BUILTIN_NODES = (
    SourceNode,
    SelectNode,
    DropNode,
    RenameNode,
    CastNode,
    FilterNode,
    MissingNode,
    DedupeNode,
    SortNode,
    DeriveNode,
    AggregateNode,
    JoinNode,
    UnionNode,
    ValidateNode,
    ProfileNode,
    ExportNode,
)


@lru_cache(maxsize=1)
def builtin_registry() -> NodeRegistry:
    registry = NodeRegistry()
    for node_cls in BUILTIN_NODES:
        registry.register(node_cls())
    from axiom_engine.stats.registry import method_registry  # noqa: PLC0415 - optional extra

    for method in method_registry().values():
        registry.register(stat_node(method)())
    return registry
