"""Small public SDK used by exported scripts and notebooks (P7.1).

It runs a portable workflow manifest with the *same* planner and executor as the app:

    from axiom_engine.sdk import Workflow
    wf = Workflow.from_manifest("workflow.manifest.json", workspace=".axiom-run")
    wf.bind_inputs({"<dataset_version_id>": "data/<dataset_version_id>.parquet"})
    wf.run("filter_orders").preview()      # runs the node and its ancestors (cached)
    wf.run_all(); wf.save_outputs("outputs")

Inputs are checked against the sha256 digests pinned in the manifest (strict by default).
Nothing here touches the network or executes code from the manifest: node configurations
are data for the built-in, registered nodes only.
"""

from __future__ import annotations

import json
import shutil
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import duckdb

from axiom_engine.compiler.manifest import PortableManifest
from axiom_engine.contracts.schema import DatasetSchema, quote_literal
from axiom_engine.contracts.workflow import (
    NodeRunRecord,
    NodeRunStatus,
    OutputRef,
    PortType,
    RunSummary,
    WorkflowGraph,
)
from axiom_engine.errors import EngineError
from axiom_engine.execution.context import ExecutionContext
from axiom_engine.execution.executor import FileNodeCache, execute_graph
from axiom_engine.nodes import builtin_registry
from axiom_engine.storage.local import LocalArtifactStore, sha256_file

EXT = {"application/vnd.apache.parquet": "parquet", "application/json": "json", "text/csv": "csv"}


class _Resolver:
    def __init__(self) -> None:
        self.refs: dict[str, OutputRef] = {}

    def dataset_version(self, version_id: str) -> OutputRef:
        if version_id not in self.refs:
            raise EngineError(
                "dataset_version_not_found", f"No input bound for dataset version {version_id}."
            )
        return self.refs[version_id]


@dataclass
class NodeResult:
    """The outputs of one executed node."""

    record: NodeRunRecord
    _store: LocalArtifactStore

    @property
    def status(self) -> str:
        return self.record.status.value

    def path(self, port: str | None = None) -> Path:
        outs = [o for o in self.record.outputs if port is None or o.port == port]
        if not outs:
            raise EngineError(
                "no_output", f"Node {self.record.node_id} has no output {port or ''}."
            )
        return self._store.resolve(outs[0].locator)

    def preview(self, limit: int = 10) -> Any:
        """First rows of the table output (a pandas DataFrame when pandas is installed),
        or the parsed JSON of a result output."""
        out = self.record.outputs[0] if self.record.outputs else None
        if out is None:
            return None
        p = self._store.resolve(out.locator)
        if out.port_type is PortType.TABLE:
            con = duckdb.connect()
            try:
                cur = con.execute(
                    f"SELECT * FROM read_parquet({quote_literal(str(p))}) LIMIT {int(limit)}"
                )
                try:
                    return cur.df()
                except ImportError:  # pragma: no cover - pandas missing
                    return cur.fetchall()
            finally:
                con.close()
        return json.loads(p.read_text(encoding="utf-8"))


class Workflow:
    def __init__(self, manifest: PortableManifest, workspace: Path) -> None:
        self.manifest = manifest
        self.graph: WorkflowGraph = manifest.resolved_graph
        self.workspace = workspace
        self.store = LocalArtifactStore(workspace)
        self.cache = FileNodeCache(workspace / "cache")
        self.registry = builtin_registry()
        self.resolver = _Resolver()
        self.records: dict[str, NodeRunRecord] = {}

    @classmethod
    def from_manifest(cls, path: str | Path, *, workspace: str | Path = ".axiom-run") -> Workflow:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
        return cls(PortableManifest.model_validate(data), Path(workspace))

    def bind_inputs(
        self, inputs: dict[str, str | Path], *, allow_digest_mismatch: bool = False
    ) -> None:
        pinned = {i.dataset_version_id: i for i in self.manifest.inputs}
        unknown = sorted(set(inputs) - set(pinned))
        if unknown:
            raise EngineError("unknown_input", f"The manifest has no input {unknown[0]}.")
        missing = sorted(set(pinned) - set(inputs))
        if missing:
            raise EngineError("missing_input", f"No file given for input {missing[0]}.")
        for vid, raw in inputs.items():
            path = Path(raw)
            if not path.is_file():
                raise EngineError("input_not_found", f"Input file not found: {path}")
            digest = "sha256:" + sha256_file(path)[0]
            spec = pinned[vid]
            if digest != spec.digest and not allow_digest_mismatch:
                raise EngineError(
                    "input_digest_mismatch",
                    f"Input {vid} has digest {digest[:19]}… but the manifest pins {spec.digest[:19]}…; this is not the data the workflow was built on.",
                )
            staged = self.store.new_staging_dir() / "input.parquet"
            shutil.copyfile(path, staged)
            blob = self.store.commit_file(staged)
            con = duckdb.connect()
            try:
                q = f"SELECT count(*) FROM read_parquet({quote_literal(str(path))})"
                rows = con.execute(q).fetchall()
            finally:
                con.close()
            self.resolver.refs[vid] = OutputRef(
                port="table",
                port_type=PortType.TABLE,
                digest=blob.digest,
                locator=blob.locator,
                media_type="application/vnd.apache.parquet",
                byte_size=blob.byte_size,
                row_count=int(rows[0][0]),
                dataset_schema=DatasetSchema.model_validate(spec.dataset_schema.model_dump()),
            )

    def _subgraph(self, node_id: str) -> WorkflowGraph:
        ids = {n.id for n in self.graph.nodes}
        if node_id not in ids:
            raise EngineError("unknown_node", f"No node {node_id!r} in this workflow.")
        parents: dict[str, set[str]] = {n: set() for n in ids}
        for e in self.graph.edges:
            parents[e.to_node].add(e.from_node)
        keep, stack = set(), [node_id]
        while stack:
            n = stack.pop()
            if n not in keep:
                keep.add(n)
                stack.extend(parents[n])
        return WorkflowGraph(
            nodes=[n for n in self.graph.nodes if n.id in keep],
            edges=[e for e in self.graph.edges if e.to_node in keep and e.from_node in keep],
        )

    def _execute(self, graph: WorkflowGraph) -> RunSummary:
        summary = execute_graph(
            graph,
            self.registry,
            self.resolver,
            self.store,
            ExecutionContext(self.workspace / "tmp"),
            cache=self.cache,
        )
        for rec in summary.nodes:
            self.records[rec.node_id] = rec
        failed = [r for r in summary.nodes if r.status is NodeRunStatus.FAILED]
        if failed:
            raise EngineError(
                "node_failed",
                f"Node {failed[0].node_id} failed: {failed[0].error_code}: {failed[0].error_message}",
            )
        return summary

    def run(self, node_id: str) -> NodeResult:
        """Run one node (its ancestors are reused from the cache when unchanged)."""
        self._execute(self._subgraph(node_id))
        return NodeResult(self.records[node_id], self.store)

    def run_all(self) -> RunSummary:
        return self._execute(self.graph)

    def save_outputs(self, out_dir: str | Path) -> list[Path]:
        """Copy every non-source node output to ``out_dir`` as ``<node>.<port>.<ext>``."""
        out = Path(out_dir)
        out.mkdir(parents=True, exist_ok=True)
        written = []
        for rec in self.records.values():
            if rec.node_type == "dataset.source":
                continue
            for o in rec.outputs:
                target = out / f"{rec.node_id}.{o.port}.{EXT.get(o.media_type, 'bin')}"
                shutil.copyfile(self.store.resolve(o.locator), target)
                written.append(target)
        return sorted(written)


__all__ = ["NodeResult", "Workflow"]
