from __future__ import annotations

import json
from pathlib import Path

import duckdb
import pytest
from openpyxl import Workbook

from axiom_engine.contracts.ingestion import (
    ColumnSpec,
    ImportOptions,
    OnRowError,
    SourceFormat,
    XlsxOptions,
)
from axiom_engine.contracts.schema import LogicalType
from axiom_engine.errors import EngineError
from axiom_engine.execution.context import ExecutionContext
from axiom_engine.ingestion import xlsx as xlsx_mod
from axiom_engine.ingestion.parquet import import_parquet, inspect_parquet
from axiom_engine.ingestion.service import detect_format
from axiom_engine.ingestion.xlsx import import_xlsx, inspect_xlsx, validate_container
from tests.fixture_builders import write_golden_xlsx, write_zip


def _ctx(tmp: Path) -> ExecutionContext:
    return ExecutionContext(tmp / "ctx")


def _specs(types: list[tuple[str, LogicalType]]) -> list[ColumnSpec]:
    return [ColumnSpec(source_index=i, name=n, logical_type=t) for i, (n, t) in enumerate(types)]


# --- XLSX -----------------------------------------------------------------------------
def test_xlsx_header_row_and_sheet_selection(tmp_path: Path) -> None:
    path = write_golden_xlsx(tmp_path / "t.xlsx", header_row=3)
    ins = inspect_xlsx(path, XlsxOptions(header_row=3), _ctx(tmp_path))
    assert ins.format is SourceFormat.XLSX
    assert ins.sheets == ["Orders", "Notes"]
    assert ins.xlsx is not None and ins.xlsx.sheet == "Orders"
    assert [c.suggested_name for c in ins.columns][:2] == ["order_id", "customer_id"]
    assert ins.columns[3].suggested_type is LogicalType.DATE
    assert ins.sample_rows[0][3] == "2024-01-05"
    other = inspect_xlsx(path, XlsxOptions(sheet="Notes"), _ctx(tmp_path))
    assert [c.source_name for c in other.columns] == ["This sheet is not imported"]
    with pytest.raises(EngineError) as err:
        inspect_xlsx(path, XlsxOptions(sheet="Missing"), _ctx(tmp_path))
    assert err.value.code == "xlsx_sheet_missing"


def test_xlsx_formulas_blank_rows_and_worksheet_row_evidence(tmp_path: Path) -> None:
    wb = Workbook()
    ws = wb.active
    assert ws is not None
    ws.append(["id", "amount", "doubled"])  # row 1
    ws.append([1, 10.5, "=B2*2"])  # row 2: formula without cached value
    ws.append([None, None, None])  # row 3: blank -> skipped
    ws.append([2, "abc", None])  # row 4: invalid float
    ws.append([3, 7.25, None])  # row 5
    path = tmp_path / "f.xlsx"
    wb.save(path)
    ins = inspect_xlsx(path, XlsxOptions(), _ctx(tmp_path))
    codes = {w.code for w in ins.warnings}
    assert {"xlsx_formulas_cached", "xlsx_formula_no_cache", "xlsx_blank_rows"} <= codes
    opts = ImportOptions(
        format=SourceFormat.XLSX,
        xlsx=XlsxOptions(sheet=ins.xlsx.sheet if ins.xlsx else None),
        columns=_specs(
            [
                ("id", LogicalType.INTEGER),
                ("amount", LogicalType.FLOAT),
                ("doubled", LogicalType.FLOAT),
            ]
        ),
    )
    outcome, pq, rejects = import_xlsx(path, opts, tmp_path / "o", _ctx(tmp_path))
    assert outcome.row_count == 2 and outcome.rejected_line_count == 1
    assert outcome.location_label == "1-based worksheet row number"
    assert rejects is not None
    data = json.loads(rejects.read_text(encoding="utf-8"))
    assert [(r["line"], r["column"]) for r in data["rows"]] == [(4, "amount")]
    rows = duckdb.connect().execute(f"SELECT * FROM read_parquet('{pq.as_posix()}')").fetchall()
    assert rows == [(1, 10.5, None), (3, 7.25, None)]  # uncached formula -> missing, warned


def test_xlsx_fail_policy_reports_worksheet_rows(tmp_path: Path) -> None:
    wb = Workbook()
    ws = wb.active
    assert ws is not None
    for row in (["n"], [1], ["x"], [3]):
        ws.append(row)
    path = tmp_path / "p.xlsx"
    wb.save(path)
    opts = ImportOptions(
        format=SourceFormat.XLSX,
        xlsx=XlsxOptions(sheet="Sheet"),
        columns=_specs([("n", LogicalType.INTEGER)]),
        on_row_error=OnRowError.FAIL,
    )
    with pytest.raises(EngineError) as err:
        import_xlsx(path, opts, tmp_path / "o", _ctx(tmp_path))
    assert err.value.code == "rows_rejected" and err.value.details["first_lines"] == [3]


def test_xlsx_container_rejections(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    macro = write_zip(
        tmp_path / "m.xlsx", {"xl/workbook.xml": b"<x/>", "xl/vbaProject.bin": b"\x00"}
    )
    traversal = write_zip(tmp_path / "t.xlsx", {"xl/workbook.xml": b"<x/>", "../evil": b"x"})
    not_excel = write_zip(tmp_path / "n.xlsx", {"word/document.xml": b"<x/>"})
    for path, code in (
        (macro, "xlsx_macros"),
        (traversal, "xlsx_unsafe"),
        (not_excel, "xlsx_invalid"),
    ):
        with pytest.raises(EngineError) as err:
            validate_container(path)
        assert err.value.code == code, path.name
    big = write_golden_xlsx(tmp_path / "big.xlsx")
    monkeypatch.setattr(xlsx_mod, "MAX_EXPANDED_BYTES", 1000)
    with pytest.raises(EngineError) as err:
        validate_container(big)
    assert err.value.code == "xlsx_too_large"


def test_xlsx_external_links_warned(tmp_path: Path) -> None:
    linked = write_zip(
        tmp_path / "l.xlsx",
        {"xl/workbook.xml": b"<x/>", "xl/externalLinks/externalLink1.xml": b"<x/>"},
    )
    assert [w.code for w in validate_container(linked)] == ["xlsx_external_links"]


# --- Parquet --------------------------------------------------------------------------
def _parquet(tmp: Path, sql: str) -> Path:
    path = tmp / "p.parquet"
    duckdb.connect().execute(f"COPY ({sql}) TO '{path.as_posix()}' (FORMAT parquet)")
    return path


def test_parquet_cast_rejections_with_row_numbers(tmp_path: Path) -> None:
    path = _parquet(
        tmp_path, "SELECT * FROM (VALUES (1, '1.5'), (2, 'x'), (3, NULL), (4, '4')) t(id, amount)"
    )
    ins = inspect_parquet(path, _ctx(tmp_path))
    assert ins.total_rows == 4 and ins.columns[1].suggested_type is LogicalType.STRING
    opts = ImportOptions(
        format=SourceFormat.PARQUET,
        columns=_specs([("id", LogicalType.INTEGER), ("amount", LogicalType.FLOAT)]),
    )
    outcome, pq, rejects = import_parquet(path, opts, tmp_path / "o", _ctx(tmp_path))
    assert outcome.row_count == 3 and outcome.rejected_line_count == 1
    assert rejects is not None
    ev = json.loads(rejects.read_text(encoding="utf-8"))["rows"]
    assert [(r["line"], r["column"], r["raw_line"]) for r in ev] == [(2, "amount", "x")]
    rows = duckdb.connect().execute(f"SELECT * FROM read_parquet('{pq.as_posix()}')").fetchall()
    assert rows == [(1, 1.5), (3, None), (4, 4.0)]  # genuine null preserved, not rejected
    strict = opts.model_copy(update={"on_row_error": OnRowError.FAIL})
    with pytest.raises(EngineError) as err:
        import_parquet(path, strict, tmp_path / "o2", _ctx(tmp_path))
    assert err.value.details["first_lines"] == [2]


def test_parquet_nested_and_invalid(tmp_path: Path) -> None:
    path = _parquet(tmp_path, "SELECT 1 AS id, {'a': 1} AS s, [1, 2] AS l")
    ins = inspect_parquet(path, _ctx(tmp_path))
    assert [c.suggested_type for c in ins.columns] == [
        LogicalType.INTEGER,
        LogicalType.STRING,
        LogicalType.STRING,
    ]
    assert sum(w.code == "nested_as_text" for w in ins.warnings) == 2
    enc = tmp_path / "e.parquet"
    enc.write_bytes(b"PARE" + b"\x00" * 16 + b"PARE")
    trunc = tmp_path / "t.parquet"
    trunc.write_bytes(path.read_bytes()[:-10])
    for p, code in ((enc, "parquet_encrypted"), (trunc, "parquet_invalid")):
        with pytest.raises(EngineError) as err:
            inspect_parquet(p, _ctx(tmp_path))
        assert err.value.code == code
    assert detect_format(path, "x.parquet") is SourceFormat.PARQUET
    with pytest.raises(EngineError) as err:
        detect_format(path, "x.csv")
    assert err.value.code == "format_mismatch"


def test_xlsx_header_row_is_never_silently_shifted(tmp_path: Path) -> None:
    path = write_golden_xlsx(tmp_path / "t.xlsx", header_row=2)
    ins = inspect_xlsx(path, XlsxOptions(header_row=1), _ctx(tmp_path))
    # Row 1 is a title row: it is reported as the header (one column) instead of being
    # skipped behind the user's back; the user must choose header row 2.
    assert [c.source_name for c in ins.columns] == ["Synthetic export — title row"]
    assert ins.sample_row_count == 0
    assert any(w.code == "inconsistent_rows" for w in ins.warnings)
