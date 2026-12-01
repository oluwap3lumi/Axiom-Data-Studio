from __future__ import annotations

import json
from pathlib import Path

import duckdb
import pytest
from pydantic import ValidationError

from axiom_engine.contracts.ingestion import (
    ColumnSpec,
    CsvDialect,
    CsvEncoding,
    ImportOptions,
    OnRowError,
)
from axiom_engine.contracts.profile import ProfileConfig
from axiom_engine.contracts.schema import LogicalType
from axiom_engine.errors import EngineError, OperationCancelledError
from axiom_engine.execution.context import ExecutionContext
from axiom_engine.ingestion.csv import import_csv, inspect_csv
from axiom_engine.profiling.basic import profile_parquet
from axiom_engine.storage.local import sha256_file
from tests.conftest import FIXTURES

MALFORMED_COLS = [
    ColumnSpec(source_index=0, name="order_id", logical_type=LogicalType.INTEGER),
    ColumnSpec(source_index=1, name="region", logical_type=LogicalType.STRING),
    ColumnSpec(source_index=2, name="order_date", logical_type=LogicalType.DATE),
    ColumnSpec(source_index=3, name="amount", logical_type=LogicalType.FLOAT),
]
DIALECT = CsvDialect(delimiter=",", quote='"', escape='"', has_header=True)


def _ctx(tmp_path: Path) -> ExecutionContext:
    return ExecutionContext(tmp_path / "ctx")


def test_malformed_rows_rejected_with_line_evidence(tmp_path: Path) -> None:
    src = FIXTURES / "orders_malformed.csv"
    before = sha256_file(src)
    outcome, pq, rejects = import_csv(
        src,
        ImportOptions(dialect=DIALECT, columns=MALFORMED_COLS),
        tmp_path / "o",
        _ctx(tmp_path),
    )
    assert outcome.row_count == 2
    assert outcome.rejected_line_count == 3
    assert rejects is not None
    data = json.loads(rejects.read_text(encoding="utf-8"))
    by_line = {r["line"]: r for r in data["rows"]}
    assert set(by_line) == {3, 4, 5}
    assert by_line[3]["column"] == "order_date" and by_line[3]["error_type"] == "CAST"
    assert by_line[4]["column"] == "amount"
    assert '"c3"' not in by_line[4]["message"] and "'amount'" in by_line[4]["message"]
    assert by_line[5]["error_type"] == "TOO MANY COLUMNS"
    assert any(w.code == "rows_rejected" for w in outcome.warnings)
    rows = (
        duckdb.connect()
        .execute(f"SELECT order_id, region FROM read_parquet('{pq.as_posix()}')")
        .fetchall()
    )
    assert rows == [(1, "North"), (5, 'Quoted "name"')]
    assert sha256_file(src) == before  # source never mutated


def test_fail_mode_creates_no_snapshot(tmp_path: Path) -> None:
    opts = ImportOptions(dialect=DIALECT, columns=MALFORMED_COLS, on_row_error=OnRowError.FAIL)
    with pytest.raises(EngineError) as err:
        import_csv(FIXTURES / "orders_malformed.csv", opts, tmp_path / "o", _ctx(tmp_path))
    assert err.value.code == "rows_rejected"
    assert err.value.details["first_lines"] == [3, 4, 5]
    assert "abc" not in err.value.message  # no raw values in error messages
    assert not (tmp_path / "o" / "normalized.parquet").exists()


def test_latin1_semicolon(tmp_path: Path) -> None:
    ins = inspect_csv(
        FIXTURES / "orders_semicolon_latin1.csv",
        CsvDialect(encoding=CsvEncoding.LATIN1),
        _ctx(tmp_path),
    )
    assert ins.dialect.delimiter == ";"
    assert [c.source_name for c in ins.columns] == ["id", "city", "value"]
    assert ins.sample_rows[0][1] == "São Paulo"
    # "1,5" is not a valid float with '.' decimals -> stays text; never silently coerced
    assert ins.columns[2].suggested_type is LogicalType.STRING


def test_utf16_bom_detected(tmp_path: Path) -> None:
    ins = inspect_csv(FIXTURES / "orders_utf16.csv", CsvDialect(), _ctx(tmp_path))
    assert ins.dialect.encoding is CsvEncoding.UTF16
    assert any(w.code == "encoding_detected" for w in ins.warnings)
    assert [r[1] for r in ins.sample_rows] == ["Åsa", "中文"]


@pytest.mark.parametrize(
    ("content", "code"),
    [
        (b"", "empty_file"),
        (b"PK\x03\x04rest-of-zip", "unsupported_format"),
        (b"PAR1....", "unsupported_format"),
        (b"a,b\n1,\x00\x002\n", "binary_file"),
    ],
)
def test_rejects_unsafe_or_unsupported_bytes(tmp_path: Path, content: bytes, code: str) -> None:
    src = tmp_path / "x.csv"
    src.write_bytes(content)
    with pytest.raises(EngineError) as err:
        inspect_csv(src, CsvDialect(), _ctx(tmp_path))
    assert err.value.code == code


def test_adversarial_column_names(tmp_path: Path) -> None:
    """Names that collide with SQL keywords/aliases or contain quotes must round-trip."""
    src = tmp_path / "names.csv"
    src.write_text('v,c,"we""ird",select,snapshot\n1,2,3,4,5\n1,2,3,4,6\n', encoding="utf-8")
    ctx = _ctx(tmp_path)
    ins = inspect_csv(src, CsvDialect(), ctx)
    names = [c.suggested_name for c in ins.columns]
    assert names == ["v", "c", 'we"ird', "select", "snapshot"]
    cols = [
        ColumnSpec(source_index=i, name=n, logical_type=LogicalType.INTEGER)
        for i, n in enumerate(names)
    ]
    outcome, pq, _ = import_csv(
        src, ImportOptions(dialect=ins.dialect, columns=cols), tmp_path / "o", ctx
    )
    env = profile_parquet(
        pq,
        outcome.dataset_schema,
        ProfileConfig(),
        ctx,
        dataset_version_id=None,
        artifact_digest="x",
    )
    profiled = {c.name: c for c in env.result.columns}
    assert profiled["v"].categorical is not None
    assert profiled["v"].categorical.top_values[0].count == 2
    assert profiled["snapshot"].distinct_count == 2


def test_rename_exclude_and_decimal(tmp_path: Path) -> None:
    cols = [
        ColumnSpec(source_index=0, name="id", logical_type=LogicalType.INTEGER, include=False),
        ColumnSpec(source_index=1, name="Region Name", logical_type=LogicalType.STRING),
        ColumnSpec(source_index=2, name="day", logical_type=LogicalType.STRING),
        ColumnSpec(
            source_index=3,
            name="amount_usd",
            logical_type=LogicalType.DECIMAL,
            precision=12,
            scale=2,
            unit="USD",
        ),
    ]
    outcome, pq, _ = import_csv(
        FIXTURES / "orders_malformed.csv",
        ImportOptions(dialect=DIALECT, columns=cols),
        tmp_path / "o",
        _ctx(tmp_path),
    )
    assert [c.name for c in outcome.dataset_schema.columns] == ["Region Name", "day", "amount_usd"]
    assert outcome.dataset_schema.columns[2].unit == "USD"
    # invalid date is fine as string; 'abc' amount and the extra-column line are rejected
    assert outcome.rejected_line_count == 2
    total = (
        duckdb.connect()
        .execute(f"SELECT sum(amount_usd) FROM read_parquet('{pq.as_posix()}')")
        .fetchone()
    )
    assert total is not None and str(total[0]) == "80.00"  # 10 + 20 + 50, exact decimal


def test_column_count_mismatch(tmp_path: Path) -> None:
    opts = ImportOptions(dialect=DIALECT, columns=MALFORMED_COLS[:3])
    with pytest.raises(EngineError) as err:
        import_csv(FIXTURES / "orders_malformed.csv", opts, tmp_path / "o", _ctx(tmp_path))
    assert err.value.code == "column_count_mismatch"


def test_options_validation() -> None:
    with pytest.raises(ValidationError):  # duplicate names, case-insensitive
        ImportOptions(
            dialect=DIALECT,
            columns=[
                ColumnSpec(source_index=0, name="A", logical_type=LogicalType.STRING),
                ColumnSpec(source_index=1, name="a", logical_type=LogicalType.STRING),
            ],
        )
    with pytest.raises(ValidationError):  # decimal without precision
        ImportOptions(
            dialect=DIALECT,
            columns=[
                ColumnSpec(source_index=0, name="x", logical_type=LogicalType.DECIMAL),
            ],
        )
    with pytest.raises(ValidationError):  # out of order / missing columns
        ImportOptions(
            dialect=DIALECT,
            columns=[
                ColumnSpec(source_index=1, name="x", logical_type=LogicalType.STRING),
            ],
        )
    with pytest.raises(ValidationError):  # multi-char delimiter
        CsvDialect(delimiter="||")
    with pytest.raises(ValidationError):  # unresolved dialect
        ImportOptions(
            dialect=CsvDialect(),
            columns=[
                ColumnSpec(source_index=0, name="x", logical_type=LogicalType.STRING),
            ],
        )


def test_cancellation_before_work(tmp_path: Path) -> None:
    ctx = _ctx(tmp_path)
    ctx.cancel()
    with pytest.raises(OperationCancelledError):
        inspect_csv(FIXTURES / "orders_golden.csv", CsvDialect(), ctx)


def test_preamble_lines_detected_recorded_and_honoured(tmp_path: Path) -> None:
    src = tmp_path / "pre.csv"
    src.write_text(
        "Report generated 2024-02-01\nSource: synthetic\nid,amount\n1,10\n2,abc\n3,30\n",
        encoding="utf-8",
    )
    ctx = _ctx(tmp_path)
    ins = inspect_csv(src, CsvDialect(), ctx)
    assert ins.dialect.skip_rows == 2
    assert [c.source_name for c in ins.columns] == ["id", "amount"]
    assert ins.sample_rows[0] == ["1", "10"]
    assert any(w.code == "leading_lines_skipped" for w in ins.warnings)
    cols = [
        ColumnSpec(source_index=0, name="id", logical_type=LogicalType.INTEGER),
        ColumnSpec(source_index=1, name="amount", logical_type=LogicalType.FLOAT),
    ]
    outcome, _pq, rejects = import_csv(
        src, ImportOptions(dialect=ins.dialect, columns=cols), tmp_path / "o", ctx
    )
    assert outcome.row_count == 2 and outcome.rejected_line_count == 1
    assert rejects is not None
    row = json.loads(rejects.read_text(encoding="utf-8"))["rows"][0]
    assert (row["line"], row["raw_line"]) == (5, "2,abc")  # physical line, clean raw text
    # an explicit user choice overrides detection
    explicit = inspect_csv(src, CsvDialect(skip_rows=0, delimiter=","), ctx)
    assert explicit.dialect.skip_rows == 0
