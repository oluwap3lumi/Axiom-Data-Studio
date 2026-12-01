"""Helpers for statistical method tests: write typed Parquet snapshots, parse NIST StRD."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

import duckdb

from axiom_engine.contracts.schema import ColumnSchema, DatasetSchema, LogicalType
from axiom_engine.contracts.stats import StatEnvelope
from axiom_engine.execution.context import ExecutionContext
from axiom_engine.stats.core import run_method
from axiom_engine.stats.registry import get_method

NIST = Path(__file__).resolve().parents[1] / "fixtures" / "nist"

SQL_TYPES = {
    LogicalType.STRING: "VARCHAR",
    LogicalType.INTEGER: "BIGINT",
    LogicalType.FLOAT: "DOUBLE",
    LogicalType.BOOLEAN: "BOOLEAN",
    LogicalType.DATE: "DATE",
    LogicalType.DECIMAL: "DECIMAL(12,2)",
}


def write_table(
    path: Path,
    columns: dict[str, tuple[LogicalType, list[Any]]],
    units: dict[str, str] | None = None,
) -> tuple[Path, DatasetSchema]:
    con = duckdb.connect()
    # Parallel unnest of typed list parameters: fast, keeps NULL distinct from NaN.
    select = ", ".join(
        f'unnest(${i + 1}::{SQL_TYPES[t]}[]) AS "{k}"'
        for i, (k, (t, _)) in enumerate(columns.items())
    )
    params = [vals for _, vals in columns.values()]
    con.execute(f"COPY (SELECT {select}) TO '{path.as_posix()}' (FORMAT parquet)", params)
    con.close()
    schema = DatasetSchema(
        columns=[
            ColumnSchema(
                name=k,
                logical_type=t,
                unit=(units or {}).get(k),
                precision=12 if t is LogicalType.DECIMAL else None,
                scale=2 if t is LogicalType.DECIMAL else None,
            )
            for k, (t, _) in columns.items()
        ]
    )
    return path, schema


def run(
    tmp_path: Path, method_id: str, path: Path, schema: DatasetSchema, config: dict[str, Any]
) -> StatEnvelope:
    ctx = ExecutionContext(tmp_path / "ctx")
    return run_method(
        get_method(method_id),
        path,
        schema,
        config,
        ctx,
        dataset_version_id=None,
        artifact_digest="sha256:test",
    )


def table(env: StatEnvelope, name: str) -> list[dict[str, Any]]:
    t = next(t for t in env.result.tables if t.name == name)
    return [dict(zip(t.columns, r, strict=True)) for r in t.rows]


def _lines(name: str) -> list[str]:
    return (NIST / name).read_text(encoding="latin-1").splitlines()


def _range(lines: list[str], label: str) -> tuple[int, int]:
    for ln in lines[:20]:
        m = re.search(rf"{label}\s*:\s*lines\s+(\d+)\s+to\s+(\d+)", ln)
        if m:
            return int(m.group(1)), int(m.group(2))
    raise ValueError(label)


def nist_data(name: str) -> list[list[float]]:
    """Numeric rows of the data block (header line(s) skipped)."""
    lines = _lines(name)
    a, b = _range(lines, "Data")
    out = []
    for ln in lines[a - 1 : b]:
        parts = ln.split()
        try:
            out.append([float(p) for p in parts])
        except ValueError:
            continue  # column header line
    return out


def nist_certified(name: str) -> str:
    lines = _lines(name)
    a, b = _range(lines, "Certified Values")
    return "\n".join(lines[a - 1 : b + 3])


def certified_number(block: str, pattern: str) -> float:
    m = re.search(pattern + r"\s*:?\s*([-+]?[\d.]+(?:[Ee][-+]?\d+)?)", block)
    if not m:
        raise ValueError(pattern)
    return float(m.group(1))
