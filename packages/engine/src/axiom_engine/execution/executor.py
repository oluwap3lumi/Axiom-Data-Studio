"""Deterministic workflow executor.

* Nodes run in the planner's deterministic topological order, one at a time.
* Fail-fast: after a failure no new node starts; descendants of the failed node are
  ``skipped`` (reason recorded) and other pending nodes are ``skipped`` (run stopped).
* Cancellation: checked before each node and inside DuckDB via interrupt; pending nodes
  become ``cancelled``. Outputs already committed stay available.
* Cache: only for ``cacheable`` (deterministic, side-effect-free) nodes. The key covers node
  type/version, canonical config, input digests per port and the environment hash. A hit is
  used only if every cached artifact still exists and verifies.
"""

from __future__ import annotations

import json
import shutil
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol

from axiom_engine.contracts.workflow import (
    NodeRunRecord,
    NodeRunStatus,
    OutputRef,
    RunSummary,
    WorkflowGraph,
    canonical_hash,
)
from axiom_engine.environment import environment_hash
from axiom_engine.errors import EngineError, OperationCancelledError
from axiom_engine.execution.context import ExecutionContext
from axiom_engine.execution.planner import Plan, plan_graph
from axiom_engine.execution.registry import NodeContext, NodeRegistry, ProducedOutput, TableInput
from axiom_engine.storage.local import LocalArtifactStore


class InputResolver(Protocol):
    def dataset_version(self, version_id: str) -> OutputRef: ...


class NodeCache(Protocol):
    def lookup(self, key: str) -> list[OutputRef] | None: ...

    def store(self, key: str, outputs: list[OutputRef]) -> None: ...


class NullCache:
    def lookup(self, key: str) -> list[OutputRef] | None:
        return None

    def store(self, key: str, outputs: list[OutputRef]) -> None:
        return None


@dataclass
class ExecutionHooks:
    on_node_start: Callable[[str], None] | None = None
    on_node_finish: Callable[[NodeRunRecord], None] | None = None


def cache_key(
    node_type: str, version: int, config: dict[str, Any], inputs: dict[str, str], env_hash: str
) -> str:
    return "sha256:" + canonical_hash(
        {"type": node_type, "version": version, "config": config, "inputs": inputs, "env": env_hash}
    )


class WorkflowError(EngineError):
    pass


def execute_graph(
    graph: WorkflowGraph,
    registry: NodeRegistry,
    resolver: InputResolver,
    store: LocalArtifactStore,
    ctx: ExecutionContext,
    *,
    cache: NodeCache | None = None,
    hooks: ExecutionHooks | None = None,
    run_id: str | None = None,
    env_hash: str | None = None,
) -> RunSummary:
    cache = cache or NullCache()
    hooks = hooks or ExecutionHooks()
    env = env_hash or environment_hash()

    def schema_of(version_id: str) -> Any:
        try:
            return resolver.dataset_version(version_id).dataset_schema
        except EngineError:
            return None

    plan, report = plan_graph(graph, registry, schema_of)
    if plan is None:
        raise WorkflowError(
            "invalid_workflow",
            "The workflow is not valid.",
            {"errors": [e.model_dump() for e in report.errors]},
        )
    return _run(
        plan,
        registry=registry,
        resolver=resolver,
        store=store,
        ctx=ctx,
        cache=cache,
        hooks=hooks,
        run_id=run_id,
        env=env,
    )


def _record_base(plan: Plan, node_id: str) -> dict[str, Any]:
    spec = plan.nodes[node_id]
    return {
        "node_id": node_id,
        "node_type": spec.type,
        "node_version": spec.version,
        "resolved_config": plan.configs[node_id].model_dump(mode="json"),
    }


def _run(
    plan: Plan,
    *,
    registry: NodeRegistry,
    resolver: InputResolver,
    store: LocalArtifactStore,
    ctx: ExecutionContext,
    cache: NodeCache,
    hooks: ExecutionHooks,
    run_id: str | None,
    env: str,
) -> RunSummary:
    outputs: dict[str, dict[str, OutputRef]] = {}
    records: dict[str, NodeRunRecord] = {}
    stop_reason: tuple[NodeRunStatus, str, str] | None = None  # (status, code, message)
    failed_descendants: set[str] = set()

    def finish(rec: NodeRunRecord) -> None:
        records[rec.node_id] = rec
        if hooks.on_node_finish:
            hooks.on_node_finish(rec)

    for node_id in plan.order:
        base = _record_base(plan, node_id)
        if stop_reason is None and ctx.cancelled:
            stop_reason = (
                NodeRunStatus.CANCELLED,
                "cancelled",
                "The run was cancelled before this node started.",
            )
        if stop_reason is not None:
            status, code, message = stop_reason
            if node_id in failed_descendants:
                status, code, message = (
                    NodeRunStatus.SKIPPED,
                    "upstream_failed",
                    "An upstream node failed.",
                )
            finish(NodeRunRecord(**base, status=status, error_code=code, error_message=message))
            continue
        if hooks.on_node_start:
            hooks.on_node_start(node_id)
        definition = plan.definitions[node_id]
        started = time.perf_counter()
        inputs: dict[str, TableInput] = {}
        input_digests: dict[str, str] = {}
        for port, edge in plan.incoming[node_id].items():
            ref = outputs[edge.from_node][edge.from_port]
            schema = ref.dataset_schema or plan.schemas[edge.from_node][edge.from_port]
            inputs[port] = TableInput(ref=ref, path=store.resolve(ref.locator), schema=schema)
            input_digests[port] = ref.digest
        config_json = base["resolved_config"]
        key = (
            cache_key(definition.type, definition.version, config_json, input_digests, env)
            if definition.cacheable
            else None
        )
        cached = cache.lookup(key) if key else None
        if cached is not None and all(_still_valid(store, o) for o in cached):
            outputs[node_id] = {o.port: o for o in cached}
            rows_out = next((o.row_count for o in cached if o.row_count is not None), None)
            finish(
                NodeRunRecord(
                    **base,
                    status=NodeRunStatus.SUCCEEDED,
                    cache_key=key,
                    cache_hit=True,
                    inputs=input_digests,
                    outputs=cached,
                    rows_in={p: t.ref.row_count or 0 for p, t in inputs.items()},
                    rows_out=rows_out,
                    duration_ms=int((time.perf_counter() - started) * 1000),
                )
            )
            continue
        work = store.new_staging_dir()
        nctx = NodeContext(
            node_id=node_id,
            exec_ctx=ctx,
            work_dir=work,
            resolve_dataset_version=resolver.dataset_version,
            resolve_locator=store.resolve,
            run_id=run_id,
        )
        try:
            outcome = definition.execute(nctx, plan.configs[node_id], inputs)
            committed: list[OutputRef] = []
            for out in outcome.outputs:
                if isinstance(out, ProducedOutput):
                    blob = store.commit_file(out.path)
                    committed.append(
                        OutputRef(
                            port=out.port,
                            port_type=out.port_type,
                            digest=blob.digest,
                            locator=blob.locator,
                            media_type=out.media_type,
                            byte_size=blob.byte_size,
                            row_count=out.row_count,
                            dataset_schema=out.schema,
                        )
                    )
                else:
                    committed.append(out)
            outputs[node_id] = {o.port: o for o in committed}
            if outcome.failure is not None:
                exc = outcome.failure
                failed_descendants |= plan.descendants(node_id)
                stop_reason = (
                    NodeRunStatus.SKIPPED,
                    "run_stopped",
                    "The run stopped after another node failed (fail-fast).",
                )
                finish(
                    NodeRunRecord(
                        **base,
                        status=NodeRunStatus.FAILED,
                        cache_key=key,
                        inputs=input_digests,
                        outputs=committed,
                        rows_in={p: t.ref.row_count or 0 for p, t in inputs.items()},
                        rows_out=outcome.rows_out,
                        diagnostics=_json(outcome.diagnostics),
                        warnings=outcome.warnings,
                        error_code=exc.code,
                        error_message=exc.message,
                        error_details=_json(exc.details),
                        duration_ms=int((time.perf_counter() - started) * 1000),
                    )
                )
                continue
            if key:
                cache.store(key, committed)
            finish(
                NodeRunRecord(
                    **base,
                    status=NodeRunStatus.SUCCEEDED,
                    cache_key=key,
                    inputs=input_digests,
                    outputs=committed,
                    rows_in={p: t.ref.row_count or 0 for p, t in inputs.items()},
                    rows_out=outcome.rows_out,
                    diagnostics=_json(outcome.diagnostics),
                    warnings=outcome.warnings,
                    duration_ms=int((time.perf_counter() - started) * 1000),
                )
            )
        except OperationCancelledError:
            stop_reason = (
                NodeRunStatus.CANCELLED,
                "cancelled",
                "The run was cancelled before this node started.",
            )
            finish(
                NodeRunRecord(
                    **base,
                    status=NodeRunStatus.CANCELLED,
                    inputs=input_digests,
                    error_code="cancelled",
                    error_message="Cancelled while running.",
                    duration_ms=int((time.perf_counter() - started) * 1000),
                )
            )
        except EngineError as exc:
            failed_descendants |= plan.descendants(node_id)
            stop_reason = (
                NodeRunStatus.SKIPPED,
                "run_stopped",
                "The run stopped after another node failed (fail-fast).",
            )
            finish(
                NodeRunRecord(
                    **base,
                    status=NodeRunStatus.FAILED,
                    inputs=input_digests,
                    rows_in={p: t.ref.row_count or 0 for p, t in inputs.items()},
                    error_code=exc.code,
                    error_message=exc.message,
                    error_details=_json(exc.details),
                    duration_ms=int((time.perf_counter() - started) * 1000),
                )
            )
        finally:
            store.remove_staging_dir(work)

    statuses = {r.status for r in records.values()}
    if NodeRunStatus.FAILED in statuses:
        overall = NodeRunStatus.FAILED
    elif NodeRunStatus.CANCELLED in statuses:
        overall = NodeRunStatus.CANCELLED
    else:
        overall = NodeRunStatus.SUCCEEDED
    return RunSummary(
        status=overall,
        graph_digest=plan.graph.digest(),
        nodes=[records[n] for n in plan.order],
        environment_hash=env,
    )


def _still_valid(store: LocalArtifactStore, ref: OutputRef) -> bool:
    try:
        return store.verify(ref.locator, ref.digest)
    except EngineError:
        return False


def _json(value: dict[str, Any]) -> dict[str, Any]:
    return dict(json.loads(json.dumps(value, default=str)))


class FileNodeCache:
    """JSON-file cache for CLI use (one file per key under ``root``)."""

    def __init__(self, root: Path) -> None:
        self.root = root
        root.mkdir(parents=True, exist_ok=True)

    def _path(self, key: str) -> Path:
        return self.root / (key.split(":", 1)[-1] + ".json")

    def lookup(self, key: str) -> list[OutputRef] | None:
        path = self._path(key)
        if not path.exists():
            return None
        return [OutputRef.model_validate(o) for o in json.loads(path.read_text(encoding="utf-8"))]

    def store(self, key: str, outputs: list[OutputRef]) -> None:
        tmp = self._path(key).with_suffix(".tmp")
        tmp.write_text(json.dumps([o.model_dump(mode="json") for o in outputs]), encoding="utf-8")
        shutil.move(str(tmp), self._path(key))
