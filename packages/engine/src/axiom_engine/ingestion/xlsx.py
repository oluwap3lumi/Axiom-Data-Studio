"""XLSX inspection/import via openpyxl (read-only, cached values only).

Safety (Build.md P1.1):
* the ZIP container is validated before parsing: member count, expanded size cap,
  compression-ratio heuristic, unsafe member names, encrypted entries;
* macro-enabled workbooks (``vbaProject.bin``) are rejected; macros never run;
* formulas are **not evaluated** — only values cached by the authoring application are read
  (``data_only=True``); formula cells are counted and reported, missing caches warned;
* external links are not resolved (``keep_links=False``);
* XML is parsed through defusedxml (openpyxl uses it automatically when installed).

The selected worksheet is written to an intermediate UTF-8 CSV by trusted code and then
validated by the CSV pipeline, so typing, rejection evidence and snapshots behave
identically across formats. Evidence locations are mapped back to worksheet rows.
"""

from __future__ import annotations

import csv
import datetime as dt
import zipfile
from array import array
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from axiom_engine.contracts.envelope import Notice
from axiom_engine.contracts.ingestion import (
    CsvDialect,
    ImportOptions,
    ImportOutcome,
    SourceFormat,
    SourceInspection,
    XlsxOptions,
)
from axiom_engine.errors import EngineError
from axiom_engine.execution.context import ExecutionContext
from axiom_engine.ingestion.common import XLSX_LOCATION
from axiom_engine.ingestion.csv import SNIFF_SAMPLE_ROWS, import_csv, inspect_csv

MAX_EXPANDED_BYTES = 500 * 1024 * 1024
MAX_MEMBERS = 10_000
MAX_RATIO = 200  # per-member uncompressed/compressed, for members > 10 MiB
# skip_rows=0: the header is exactly the user's chosen worksheet row; never auto-skipped.
INTERMEDIATE_DIALECT = CsvDialect(
    delimiter=",", quote='"', escape='"', has_header=True, skip_rows=0
)


@dataclass
class SheetStats:
    data_rows: int = 0
    blank_rows_skipped: int = 0
    formula_cells: int = 0
    formula_cells_without_cache: int = 0
    row_map: array[int] = field(default_factory=lambda: array("q"))
    warnings: list[Notice] = field(default_factory=list)


def validate_container(path: Path) -> list[Notice]:
    """Reject unsafe or unsupported ZIP containers before any XML is parsed."""
    warnings: list[Notice] = []
    try:
        with zipfile.ZipFile(path) as zf:
            infos = zf.infolist()
    except zipfile.BadZipFile as exc:
        raise EngineError("xlsx_invalid", "The file is not a valid XLSX (ZIP) container.") from exc
    if len(infos) > MAX_MEMBERS:
        raise EngineError("xlsx_unsafe", "The workbook contains too many internal parts.")
    total = 0
    names = set()
    for info in infos:
        name = info.filename
        if name.startswith(("/", "\\")) or ".." in name.replace("\\", "/").split("/"):
            raise EngineError("xlsx_unsafe", "The workbook contains an unsafe internal path.")
        if info.flag_bits & 0x1:
            raise EngineError("xlsx_encrypted", "Encrypted workbook parts are not supported.")
        total += info.file_size
        if (
            info.file_size > 10 * 1024 * 1024
            and info.compress_size
            and info.file_size / info.compress_size > MAX_RATIO
        ):
            raise EngineError("xlsx_unsafe", "A workbook part has a suspicious compression ratio.")
        names.add(name.lower())
    if total > MAX_EXPANDED_BYTES:
        raise EngineError(
            "xlsx_too_large",
            f"The workbook expands to more than {MAX_EXPANDED_BYTES // (1024 * 1024)} MiB.",
        )
    if "xl/workbook.xml" not in names:
        raise EngineError("xlsx_invalid", "The ZIP container is not an Excel workbook.")
    if any(n.endswith("vbaproject.bin") for n in names):
        raise EngineError(
            "xlsx_macros", "Macro-enabled workbooks are not accepted. Save as .xlsx without macros."
        )
    if any(n.startswith("xl/externallinks/") for n in names):
        warnings.append(
            Notice(
                code="xlsx_external_links",
                message="The workbook references external files. Links are not resolved; "
                "only values cached in this file are used.",
            )
        )
    return warnings


@contextmanager
def _open(path: Path, *, data_only: bool) -> Iterator[Any]:
    """Open a workbook from a binary handle.

    Staged uploads and blobs have no user-derived extension, and openpyxl rejects paths
    whose suffix is not .xlsx; a file object bypasses that check without trusting names.
    """
    # Imported lazily: openpyxl eagerly imports NumPy when it is installed, which would
    # slow the start of every job process (most jobs never read a workbook).
    from openpyxl import load_workbook  # noqa: PLC0415
    from openpyxl.utils.exceptions import InvalidFileException  # noqa: PLC0415

    with path.open("rb") as fh:
        try:
            wb = load_workbook(fh, read_only=True, data_only=data_only, keep_links=False)
        except (InvalidFileException, zipfile.BadZipFile, KeyError, OSError, ValueError) as exc:
            raise EngineError("xlsx_invalid", "The workbook could not be read.") from exc
        try:
            yield wb
        finally:
            wb.close()


def list_sheets(path: Path) -> list[str]:
    with _open(path, data_only=True) as wb:
        return [str(n) for n in wb.sheetnames]


def _text(value: Any) -> str:
    """Render a cached cell value as unambiguous text for the intermediate CSV."""
    if value is None:
        return ""
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, dt.datetime):
        if value.time() == dt.time(0, 0) and value.tzinfo is None:
            return value.date().isoformat()  # lossless: midnight timestamps parse back
        return value.isoformat(sep=" ")
    if isinstance(value, dt.date | dt.time):
        return value.isoformat()
    if isinstance(value, float):
        return repr(value)
    return str(value)


def _rows(ws: Any, header_row: int) -> Iterator[tuple[Any, ...]]:
    yield from ws.iter_rows(min_row=header_row, values_only=False)


def sheet_to_csv(
    path: Path,
    options: XlsxOptions,
    out_csv: Path,
    ctx: ExecutionContext,
    *,
    max_data_rows: int | None = None,
) -> tuple[str, SheetStats]:
    """Write the selected worksheet (header row + data rows) to ``out_csv``."""
    stats = SheetStats()
    with _open(path, data_only=True) as values_wb, _open(path, data_only=False) as formulas_wb:
        sheets = [str(n) for n in values_wb.sheetnames]
        if not sheets:
            raise EngineError("xlsx_empty", "The workbook has no worksheets.")
        sheet = options.sheet or sheets[0]
        if sheet not in sheets:
            raise EngineError("xlsx_sheet_missing", "The selected worksheet does not exist.")
        v_rows = _rows(values_wb[sheet], options.header_row)
        f_rows = _rows(formulas_wb[sheet], options.header_row)
        header: list[str] | None = None
        width = 0
        with out_csv.open("w", newline="", encoding="utf-8") as fh:
            writer = csv.writer(fh, lineterminator="\n")
            row_number = options.header_row - 1
            for v_row, f_row in zip(v_rows, f_rows, strict=False):
                row_number += 1
                if row_number % 5000 == 0:
                    ctx.check_cancelled()
                values = [c.value for c in v_row]
                for v_cell, f_cell in zip(v_row, f_row, strict=False):
                    if getattr(f_cell, "data_type", None) == "f":
                        stats.formula_cells += 1
                        if v_cell.value is None:
                            stats.formula_cells_without_cache += 1
                if header is None:
                    while values and values[-1] is None:
                        values.pop()
                    if not values:
                        raise EngineError("xlsx_no_header", "The selected header row is empty.")
                    header = [_text(v) for v in values]
                    width = len(header)
                    writer.writerow(header)
                    continue
                if all(v is None or (isinstance(v, str) and not v.strip()) for v in values):
                    stats.blank_rows_skipped += 1
                    continue
                # keep cells beyond the header only if non-empty (they will be rejected)
                while len(values) > width and values[-1] is None:
                    values.pop()
                cells = [_text(v) for v in values] + [""] * max(0, width - len(values))
                writer.writerow(cells)
                stats.data_rows += 1
                stats.row_map.append(row_number)
                if max_data_rows is not None and stats.data_rows >= max_data_rows:
                    break
        if header is None:
            raise EngineError("xlsx_no_header", "The worksheet has no rows at the header row.")
    if stats.formula_cells:
        stats.warnings.append(
            Notice(
                code="xlsx_formulas_cached",
                message=f"{stats.formula_cells} formula cell(s) were read as the values cached "
                "by the authoring application. Formulas are not recalculated.",
            )
        )
    if stats.formula_cells_without_cache:
        stats.warnings.append(
            Notice(
                code="xlsx_formula_no_cache",
                message=f"{stats.formula_cells_without_cache} formula cell(s) have no cached "
                "value and are treated as missing. Recalculate and save the workbook in a "
                "spreadsheet application to include them.",
            )
        )
    if stats.blank_rows_skipped:
        stats.warnings.append(
            Notice(
                code="xlsx_blank_rows",
                message=f"{stats.blank_rows_skipped} completely empty row(s) were skipped.",
            )
        )
    return sheet, stats


def inspect_xlsx(path: Path, options: XlsxOptions, ctx: ExecutionContext) -> SourceInspection:
    warnings = validate_container(path)
    sheets = list_sheets(path)
    tmp = ctx.temp_dir / "xlsx_inspect.csv"
    ctx.temp_dir.mkdir(parents=True, exist_ok=True)
    sheet, stats = sheet_to_csv(path, options, tmp, ctx, max_data_rows=SNIFF_SAMPLE_ROWS)
    ins = inspect_csv(tmp, INTERMEDIATE_DIALECT, ctx)
    tmp.unlink(missing_ok=True)
    return ins.model_copy(
        update={
            "format": SourceFormat.XLSX,
            "dialect": None,
            "xlsx": XlsxOptions(sheet=sheet, header_row=options.header_row),
            "sheets": sheets,
            "warnings": [*warnings, *stats.warnings, *ins.warnings],
            "inference_note": (
                f"Types were suggested from cached cell values of up to "
                f"{SNIFF_SAMPLE_ROWS:,} rows of worksheet '{sheet}'. Every row is validated "
                "against the confirmed schema during import; rows that fail are rejected "
                "with worksheet row numbers."
            ),
        }
    )


def import_xlsx(
    path: Path, options: ImportOptions, out_dir: Path, ctx: ExecutionContext
) -> tuple[ImportOutcome, Path, Path | None]:
    if options.xlsx is None:
        raise EngineError("invalid_options", "XLSX import requires worksheet options.")
    container_warnings = validate_container(path)
    out_dir.mkdir(parents=True, exist_ok=True)
    tmp = out_dir / "sheet.csv"
    _, stats = sheet_to_csv(path, options.xlsx, tmp, ctx)
    # Physical CSV line n (1 = header) -> worksheet row number.
    line_map = array("q", [options.xlsx.header_row])
    line_map.extend(stats.row_map)
    csv_options = options.model_copy(
        update={"format": SourceFormat.CSV, "dialect": INTERMEDIATE_DIALECT, "xlsx": None}
    )
    outcome, pq, rejects = import_csv(
        tmp, csv_options, out_dir, ctx, line_map=line_map, location_label=XLSX_LOCATION
    )
    tmp.unlink(missing_ok=True)
    outcome = outcome.model_copy(
        update={"warnings": [*container_warnings, *stats.warnings, *outcome.warnings]}
    )
    return outcome, pq, rejects
