"""P1 gate: equivalent CSV, XLSX and Parquet fixtures yield equal snapshots and profiles.

Snapshots are compared by schema and *content* (not byte identity), as Build.md requires.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import duckdb
import pytest

from axiom_engine.contracts.ingestion import ColumnSpec, ImportOptions, SourceFormat
from axiom_engine.contracts.profile import ProfileConfig
from axiom_engine.execution.context import ExecutionContext
from axiom_engine.ingestion.service import detect_format, import_source, inspect_source
from axiom_engine.profiling.basic import profile_parquet
from axiom_engine.storage.local import sha256_file
from tests.conftest import FIXTURES
from tests.fixture_builders import write_golden_parquet, write_golden_xlsx


def _run(path: Path, name: str, tmp: Path) -> tuple[list[tuple[Any, ...]], dict[str, Any], Any]:
    ctx = ExecutionContext(tmp / f"ctx-{name}")
    fmt = detect_format(path, path.name)
    ins = inspect_source(path, fmt, ctx)
    cols = [
        ColumnSpec(
            source_index=c.index,
            name=c.suggested_name,
            logical_type=c.suggested_type,
            precision=c.precision,
            scale=c.scale,
        )
        for c in ins.columns
    ]
    before = sha256_file(path)
    opts = ImportOptions(format=fmt, dialect=ins.dialect, xlsx=ins.xlsx, columns=cols)
    outcome, pq, rejects = import_source(path, opts, tmp / f"out-{name}", ctx)
    assert sha256_file(path) == before, "source must never be mutated"
    assert rejects is None and outcome.rejected_line_count == 0
    rows = (
        duckdb.connect()
        .execute(f"SELECT * FROM read_parquet('{pq.as_posix()}') ORDER BY ALL")
        .fetchall()
    )
    env = profile_parquet(
        pq,
        outcome.dataset_schema,
        ProfileConfig(),
        ctx,
        dataset_version_id=None,
        artifact_digest="x",
    )
    return rows, env.result.model_dump(), outcome.dataset_schema


@pytest.fixture
def sources(tmp_path: Path) -> dict[str, Path]:
    return {
        "csv": FIXTURES / "orders_golden.csv",
        "xlsx": write_golden_xlsx(tmp_path / "orders_golden.xlsx"),
        "parquet": write_golden_parquet(tmp_path / "orders_golden.parquet"),
    }


def test_formats_detected(sources: dict[str, Path]) -> None:
    assert {k: detect_format(p, p.name) for k, p in sources.items()} == {
        "csv": SourceFormat.CSV,
        "xlsx": SourceFormat.XLSX,
        "parquet": SourceFormat.PARQUET,
    }


def test_equivalent_content_schema_and_profile(sources: dict[str, Path], tmp_path: Path) -> None:
    results = {k: _run(p, k, tmp_path) for k, p in sources.items()}
    csv_rows, csv_profile, csv_schema = results["csv"]
    assert len(csv_rows) == 8
    for fmt in ("xlsx", "parquet"):
        rows, profile, schema = results[fmt]
        assert [(c.name, c.logical_type) for c in schema.columns] == [
            (c.name, c.logical_type) for c in csv_schema.columns
        ], fmt
        assert rows == csv_rows, fmt
        assert profile == csv_profile, fmt
    assert csv_profile["duplicate_row_count"] == 1
