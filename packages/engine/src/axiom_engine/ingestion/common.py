"""Shared import finalisation: row-error policy, evidence artifact and outcome."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from axiom_engine.contracts.envelope import Notice
from axiom_engine.contracts.ingestion import (
    MAX_REJECT_EVIDENCE,
    ImportOptions,
    ImportOutcome,
    OnRowError,
    RejectedRow,
)
from axiom_engine.contracts.schema import LogicalType
from axiom_engine.environment import package_version
from axiom_engine.errors import EngineError

CSV_LOCATION = "1-based physical line in the source file, header included"
XLSX_LOCATION = "1-based worksheet row number"
PARQUET_LOCATION = "1-based data row number in the Parquet file"


def finalize_import(
    *,
    options: ImportOptions,
    rejected: int,
    evidence: list[RejectedRow],
    row_count: int,
    warnings: list[Notice],
    parquet_path: Path,
    rejects_path: Path,
    location_label: str,
) -> tuple[ImportOutcome, Path, Path | None]:
    """Apply the row-error policy and build the outcome. Raises on ``fail`` policy."""
    target = options.target_schema()
    truncated = len(evidence) >= MAX_REJECT_EVIDENCE
    if rejected and options.on_row_error is OnRowError.FAIL:
        parquet_path.unlink(missing_ok=True)
        first_lines = sorted({r.line for r in evidence if r.line is not None})[:20]
        raise EngineError(
            "rows_rejected",
            f"{rejected} source record(s) could not be parsed or cast to the confirmed schema.",
            {
                "rejected_line_count": rejected,
                "first_lines": first_lines,
                "location": location_label,
            },
        )
    rejects_out: Path | None = None
    if rejected:
        payload: dict[str, Any] = {
            "schema_version": 1,
            "rejected_line_count": rejected,
            "evidence_truncated": truncated,
            "line_numbering": location_label,
            "rows": [r.model_dump() for r in evidence],
        }
        rejects_path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
        rejects_out = rejects_path
        warnings.append(
            Notice(
                code="rows_rejected",
                message=f"{rejected} source record(s) were excluded because they could not be "
                "parsed or cast. Located evidence is stored with the version.",
            )
        )
    if any(c.logical_type is LogicalType.TIMESTAMP_TZ for c in target.columns):
        warnings.append(
            Notice(
                code="timestamp_offset_policy",
                message="timestamp_tz values without an explicit offset were interpreted as UTC.",
            )
        )
    outcome = ImportOutcome(
        dataset_schema=target,
        row_count=row_count,
        rejected_line_count=rejected,
        reject_evidence_truncated=truncated,
        location_label=location_label,
        warnings=warnings,
        engine_versions={"duckdb": package_version("duckdb")},
    )
    return outcome, parquet_path, rejects_out
