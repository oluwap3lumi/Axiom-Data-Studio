"""Workflow nodes for registered statistical methods (one node type per method).

``analysis.<method id>`` takes a table and produces a ``statistical_result`` artifact: the
same :class:`StatEnvelope` (computed by the same ``run_method``) that the API and CLI return,
so the three interfaces cannot drift apart.
"""

from __future__ import annotations

import builtins
import json
from typing import Any, ClassVar

from pydantic import BaseModel

from axiom_engine.contracts.schema import DatasetSchema
from axiom_engine.contracts.workflow import PortType
from axiom_engine.execution.registry import (
    InferResult,
    NodeContext,
    NodeDefinition,
    NodeOutcome,
    PortSpec,
    ProducedOutput,
    TableInput,
)
from axiom_engine.stats.core import StatMethod, run_method


class StatNode(NodeDefinition):
    """Base class; concrete subclasses are generated per method by :func:`stat_node`."""

    method: ClassVar[StatMethod]
    category = "Statistics"
    inputs = (PortSpec("table", PortType.TABLE),)
    outputs = (PortSpec("result", PortType.STATISTICAL_RESULT),)

    def infer(self, config: Any, inputs: dict[str, DatasetSchema]) -> InferResult:
        schema = inputs.get("table")
        warnings = self.method.validate(schema, config) if schema is not None else []
        return InferResult(outputs={}, warnings=warnings)

    def execute(self, nctx: NodeContext, config: Any, inputs: dict[str, TableInput]) -> NodeOutcome:
        table = inputs["table"]
        env = run_method(
            self.method,
            table.path,
            table.schema,
            config.model_dump(mode="json"),
            nctx.exec_ctx,
            dataset_version_id=None,
            artifact_digest=table.ref.digest,
            run_id=nctx.run_id,
        )
        out = nctx.work_dir / "result.json"
        out.write_text(
            json.dumps(env.model_dump(mode="json"), ensure_ascii=False), encoding="utf-8"
        )
        return NodeOutcome(
            outputs=[
                ProducedOutput("result", PortType.STATISTICAL_RESULT, out, "application/json")
            ],
            diagnostics={
                "method": self.method.id,
                "status": env.status.value,
                "n_rows": env.result.sample.n_rows,
                "n_used": env.result.sample.n_used,
            },
            warnings=env.warnings,
        )


def stat_node(method: StatMethod) -> builtins.type[StatNode]:
    model: builtins.type[BaseModel] = method.config_model
    attrs: dict[str, Any] = {
        "method": method,
        "type": method.node_type,
        "version": method.version,
        "title": method.title,
        "description": method.purpose,
        "config_model": model,
    }
    name = "".join(p.capitalize() for p in method.id.replace(".", "_").split("_")) + "Node"
    return builtins.type(name, (StatNode,), attrs)
