"""User-authored causal DAGs and back-door identification (P5A, ADR-009).

The graph is authored and reviewed by the user; Axiom never infers or "certifies" it.

Identification (Pearl 2009, §3.3): a set Z of observed variables satisfies the back-door
criterion for the effect of T on Y when (i) no member of Z is a descendant of T and (ii) Z
d-separates T and Y in the graph with T's outgoing edges removed. If such a set exists the
ATE is identified by adjustment for Z; otherwise Axiom returns ``not_identified`` (front-door
and instrumental-variable identification are not supported yet, so they are never used
implicitly). d-separation uses networkx's ``is_d_separator`` / ``find_minimal_d_separator``.
"""

from __future__ import annotations

import itertools
from collections.abc import Iterable
from dataclasses import dataclass, field
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, model_validator

from axiom_engine.errors import EngineError

MAX_NODES = 60
MAX_EDGES = 300
MAX_PATHS = 5_000


class GraphNode(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str = Field(min_length=1, max_length=128)
    observed: bool = Field(True, description="Observed nodes must be dataset columns")


class GraphEdge(BaseModel):
    model_config = ConfigDict(extra="forbid")

    source: str = Field(min_length=1, max_length=128, description="Cause")
    target: str = Field(min_length=1, max_length=128, description="Effect")


class CausalGraph(BaseModel):
    """A directed acyclic graph authored by the user (latent nodes allowed)."""

    model_config = ConfigDict(extra="forbid")

    nodes: list[GraphNode] = Field(min_length=2, max_length=MAX_NODES)
    edges: list[GraphEdge] = Field(min_length=1, max_length=MAX_EDGES)

    @model_validator(mode="after")
    def _well_formed(self) -> CausalGraph:
        names = [n.name for n in self.nodes]
        if len(set(names)) != len(names):
            raise ValueError("node names must be unique")
        known = set(names)
        seen: set[tuple[str, str]] = set()
        for e in self.edges:
            if e.source not in known or e.target not in known:
                raise ValueError(f"edge {e.source} → {e.target} references an unknown node")
            if e.source == e.target:
                raise ValueError(f"self-loop on {e.source}")
            if (e.source, e.target) in seen:
                raise ValueError(f"duplicate edge {e.source} → {e.target}")
            seen.add((e.source, e.target))
        return self

    @property
    def observed(self) -> set[str]:
        return {n.name for n in self.nodes if n.observed}


def require_networkx() -> Any:
    try:
        import networkx as nx  # noqa: PLC0415 - optional extra
    except ImportError as exc:  # pragma: no cover - exercised only without the extra
        raise EngineError(
            "causal_extra_missing",
            "Causal analysis needs the 'causal' extra: axiom-engine[causal].",
        ) from exc
    return nx


def to_digraph(graph: CausalGraph) -> Any:
    nx = require_networkx()
    g = nx.DiGraph()
    g.add_nodes_from(n.name for n in graph.nodes)
    g.add_edges_from((e.source, e.target) for e in graph.edges)
    if not nx.is_directed_acyclic_graph(g):
        cycle = " → ".join(a for a, _ in nx.find_cycle(g))
        raise EngineError(
            "graph_cycle", f"The causal graph has a cycle ({cycle}); it must be acyclic (a DAG)."
        )
    return g


@dataclass
class Identification:
    identified: bool
    strategy: str
    adjustment_set: list[str] | None
    reason: str
    requested_set_valid: bool | None = None
    open_path: str | None = None
    directed_path: bool = True
    descendants: list[str] = field(default_factory=list)
    candidates: list[str] = field(default_factory=list)


def _fmt_path(g: Any, path: list[str]) -> str:
    out = path[0]
    for a, b in itertools.pairwise(path):
        out += f" → {b}" if g.has_edge(a, b) else f" ← {b}"
    return out


def open_backdoor_path(g_under: Any, t: str, y: str, z: Iterable[str]) -> str | None:
    """A back-door path from T to Y left open by conditioning on Z (for explanations)."""
    nx = require_networkx()
    zs = set(z)
    und = g_under.to_undirected(as_view=True)
    anc_of_z: set[str] = set(zs)
    for v in zs:
        anc_of_z |= nx.ancestors(g_under, v)
    for i, path in enumerate(nx.all_simple_paths(und, t, y)):
        if i >= MAX_PATHS:
            break
        if not g_under.has_edge(path[1], t):  # back-door paths start with an arrow into T
            continue
        open_ = True
        for a, v, b in zip(path, path[1:], path[2:], strict=False):
            collider = g_under.has_edge(a, v) and g_under.has_edge(b, v)
            if (collider and v not in anc_of_z) or (not collider and v in zs):
                open_ = False
                break
        if open_:
            return _fmt_path(g_under, path)
    return None


def identify(
    graph: CausalGraph, treatment: str, outcome: str, requested: list[str] | None
) -> Identification:
    nx = require_networkx()
    g = to_digraph(graph)
    observed = graph.observed
    for role, v in (("treatment", treatment), ("outcome", outcome)):
        if v not in g:
            raise EngineError("invalid_graph", f"The {role} '{v}' is not a node of the graph.")
        if v not in observed:
            raise EngineError("invalid_graph", f"The {role} '{v}' must be an observed node.")
    if treatment == outcome:
        raise EngineError("invalid_config", "Treatment and outcome must differ.")
    desc = nx.descendants(g, treatment)
    g_under = g.copy()
    g_under.remove_edges_from(list(g.out_edges(treatment)))
    directed = nx.has_path(g, treatment, outcome)
    candidates = sorted(observed - {treatment, outcome} - desc)
    base = {"descendants": sorted(desc), "candidates": candidates, "directed_path": directed}

    if requested is not None:
        req = list(dict.fromkeys(requested))
        problems = []
        for z in req:
            if z not in g:
                problems.append(f"'{z}' is not in the graph")
            elif z not in observed:
                problems.append(f"'{z}' is unobserved (latent) and cannot be adjusted for")
            elif z in desc:
                problems.append(
                    f"'{z}' is a descendant of the treatment (a mediator, or affected by one); "
                    "adjusting for it would block or bias the effect"
                )
            elif z in {treatment, outcome}:
                problems.append(f"'{z}' is the treatment or the outcome")
        path = None if problems else open_backdoor_path(g_under, treatment, outcome, req)
        if not problems and nx.is_d_separator(g_under, {treatment}, {outcome}, set(req)):
            return Identification(
                True,
                "back-door adjustment (user-chosen set)",
                req,
                "The chosen set satisfies the back-door criterion in the stated graph.",
                requested_set_valid=True,
                **base,
            )
        if path is None and not problems:  # d-separation failed through a collider descendant
            path = open_backdoor_path(g_under, treatment, outcome, req)
        minimal = nx.find_minimal_d_separator(
            g_under, {treatment}, {outcome}, restricted=set(candidates)
        )
        hint = (
            f" A valid set exists: {{{', '.join(sorted(minimal))}}}."
            if minimal is not None
            else " No valid adjustment set exists among observed variables (not identified)."
        )
        detail = "; ".join(problems) if problems else f"a back-door path stays open: {path}"
        raise EngineError(
            "invalid_adjustment_set",
            f"The adjustment set does not satisfy the back-door criterion: {detail}.{hint}",
            {"open_path": path},
        )

    minimal = nx.find_minimal_d_separator(
        g_under, {treatment}, {outcome}, restricted=set(candidates)
    )
    if minimal is None:
        path = open_backdoor_path(g_under, treatment, outcome, candidates)
        return Identification(
            False,
            "none",
            None,
            "No set of observed variables satisfies the back-door criterion"
            + (f": the path {path} cannot be blocked" if path else "")
            + ". Front-door and instrumental-variable identification are not supported, so no "
            "effect is estimated.",
            open_path=path,
            **base,
        )
    return Identification(
        True,
        "back-door adjustment (minimal set)",
        sorted(minimal),
        "A minimal set of observed variables satisfying the back-door criterion was found in "
        "the stated graph" + ("." if minimal else " (the empty set: no open back-door path)."),
        **base,
    )
