"""Analysis and sink nodes: quality.validate (gate), analysis.profile, export.file."""

from __future__ import annotations

import json
from typing import Any, Literal

from pydantic import Field

from axiom_engine.contracts.profile import ProfileConfig
from axiom_engine.contracts.quality import QualityConfig, RuleStatus
from axiom_engine.contracts.schema import DatasetSchema, LogicalType, quote_ident, quote_literal
from axiom_engine.contracts.workflow import PortType
from axiom_engine.execution.registry import (
    PARQUET,
    RN,
    InferResult,
    NodeContext,
    NodeDefinition,
    NodeError,
    NodeOutcome,
    PortSpec,
    ProducedOutput,
    TableInput,
    input_view_sql,
)
from axiom_engine.nodes.common import StrictModel
from axiom_engine.profiling.basic import profile_parquet
from axiom_engine.quality.basic import check_quality, validate_rules

TABLE_IN = (PortSpec("table", PortType.TABLE),)


class ValidateConfig(QualityConfig):
    on_fail: Literal["stop", "warn"] = Field(
        default="stop", description="stop: a failed rule fails the node and stops downstream work"
    )


class ValidateNode(NodeDefinition):
    type = "quality.validate"
    title = "Quality gate"
    category = "Quality"
    description = (
        "Checks data-quality rules (quality.basic v1). Passes the table through unchanged and "
        "emits the quality report. With on_fail=stop, any failed rule fails the node (the report "
        "is still kept as evidence) and downstream nodes are skipped."
    )
    inputs = TABLE_IN
    outputs = (PortSpec("table", PortType.TABLE), PortSpec("report", PortType.QUALITY_REPORT))
    config_model = ValidateConfig

    def infer(self, config: Any, inputs: dict[str, DatasetSchema]) -> InferResult:
        quality = QualityConfig(rules=config.rules, evidence_limit=config.evidence_limit)
        validate_rules(inputs["table"], quality)
        return InferResult(outputs={"table": inputs["table"]})

    def execute(self, nctx: NodeContext, config: Any, inputs: dict[str, TableInput]) -> NodeOutcome:
        table = inputs["table"]
        quality = QualityConfig(rules=config.rules, evidence_limit=config.evidence_limit)
        env = check_quality(
            table.path,
            table.schema,
            quality,
            nctx.exec_ctx,
            rejected_line_count=0,
            include_import_rule=False,
            dataset_version_id=None,
            artifact_digest=table.ref.digest,
            run_id=nctx.run_id,
        )
        out = nctx.work_dir / "quality.json"
        out.write_text(
            json.dumps(env.model_dump(mode="json"), ensure_ascii=False), encoding="utf-8"
        )
        r = env.result
        failed = [x.rule_id for x in r.results if x.status is RuleStatus.FAILED]
        failure = None
        if failed and config.on_fail == "stop":
            failure = NodeError(
                "quality_gate_failed",
                f"{len(failed)} quality rule(s) failed: {', '.join(failed[:10])}.",
                details={"failed_rules": failed},
            )
        return NodeOutcome(
            outputs=[
                table.ref.model_copy(update={"port": "table"}),
                ProducedOutput("report", PortType.QUALITY_REPORT, out, "application/json"),
            ],
            diagnostics={"passed": r.passed, "failed": r.failed, "not_evaluated": r.not_evaluated},
            rows_out=table.ref.row_count,
            failure=failure,
        )


class ProfileNode(NodeDefinition):
    type = "analysis.profile"
    title = "Profile"
    category = "Analysis"
    description = (
        "Computes the profile.basic v1 profile (exact or seeded sample) of the input table."
    )
    inputs = TABLE_IN
    outputs = (PortSpec("profile", PortType.PROFILE),)
    config_model = ProfileConfig

    def infer(self, config: Any, inputs: dict[str, DatasetSchema]) -> InferResult:
        return InferResult(outputs={})

    def execute(self, nctx: NodeContext, config: Any, inputs: dict[str, TableInput]) -> NodeOutcome:
        table = inputs["table"]
        env = profile_parquet(
            table.path,
            table.schema,
            config,
            nctx.exec_ctx,
            dataset_version_id=None,
            artifact_digest=table.ref.digest,
            run_id=nctx.run_id,
        )
        out = nctx.work_dir / "profile.json"
        out.write_text(
            json.dumps(env.model_dump(mode="json"), ensure_ascii=False), encoding="utf-8"
        )
        return NodeOutcome(
            outputs=[ProducedOutput("profile", PortType.PROFILE, out, "application/json")],
            diagnostics={
                "exact": env.population.exact,
                "profiled_rows": env.result.profiled_row_count,
            },
        )


class ExportConfig(StrictModel):
    format: Literal["csv", "parquet"] = "csv"
    spreadsheet_safe: bool = Field(
        default=True,
        description=(
            "CSV only: prefix text beginning with = + - @ tab or CR with ' (formula-injection "
            "protection)"
        ),
    )


class ExportNode(NodeDefinition):
    type = "export.file"
    title = "Export file"
    category = "Output"
    description = (
        "Writes the table to a downloadable CSV (UTF-8, header, spreadsheet-safe text by "
        "default) or Parquet file in current row order. Side effect: never cached."
    )
    inputs = TABLE_IN
    outputs = (PortSpec("file", PortType.FILE),)
    config_model = ExportConfig
    cacheable = False
    side_effect = True

    def infer(self, config: Any, inputs: dict[str, DatasetSchema]) -> InferResult:
        return InferResult(outputs={})

    def execute(self, nctx: NodeContext, config: Any, inputs: dict[str, TableInput]) -> NodeOutcome:
        table = inputs["table"]
        out = nctx.work_dir / f"export.{config.format}"
        cols = []
        for c in table.schema.columns:
            q = quote_ident(c.name)
            if (
                config.format == "csv"
                and config.spreadsheet_safe
                and c.logical_type is LogicalType.STRING
            ):
                cols.append(
                    f"CASE WHEN left({q}, 1) IN ('=', '+', '-', '@', chr(9), chr(13)) "
                    f"THEN '''' || {q} ELSE {q} END AS {q}"
                )
            else:
                cols.append(q)
        options = (
            "FORMAT csv, HEADER true"
            if config.format == "csv"
            else "FORMAT parquet, COMPRESSION zstd"
        )
        with nctx.exec_ctx.connect() as con:
            con.execute("SET TimeZone = 'UTC'")
            con.execute(
                f"COPY (SELECT {', '.join(cols)} FROM ({input_view_sql(table.path)}) ORDER BY "
                f"{RN}) "
                f"TO {quote_literal(str(out))} ({options})"
            )
        media = "text/csv" if config.format == "csv" else PARQUET
        return NodeOutcome(
            outputs=[
                ProducedOutput("file", PortType.FILE, out, media, row_count=table.ref.row_count)
            ],
            diagnostics={"format": config.format, "rows": table.ref.row_count},
            rows_out=table.ref.row_count,
        )
