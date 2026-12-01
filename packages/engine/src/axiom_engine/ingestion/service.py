"""Format detection and dispatch: one entry point for inspection and import."""

from __future__ import annotations

from pathlib import Path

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
from axiom_engine.ingestion.csv import import_csv, inspect_csv
from axiom_engine.ingestion.parquet import import_parquet, inspect_parquet
from axiom_engine.ingestion.xlsx import import_xlsx, inspect_xlsx

EXTENSIONS: dict[str, SourceFormat] = {
    ".csv": SourceFormat.CSV,
    ".tsv": SourceFormat.CSV,
    ".txt": SourceFormat.CSV,
    ".xlsx": SourceFormat.XLSX,
    ".parquet": SourceFormat.PARQUET,
}
MEDIA_TYPES = {
    SourceFormat.CSV: "text/csv",
    SourceFormat.XLSX: "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    SourceFormat.PARQUET: "application/vnd.apache.parquet",
}


def detect_format(path: Path, display_name: str) -> SourceFormat:
    """Decide the format from content; the extension must agree (no silent reinterpretation)."""
    ext = Path(display_name).suffix.lower()
    claimed = EXTENSIONS.get(ext)
    if claimed is None:
        raise EngineError(
            "unsupported_format",
            "Supported files: .csv, .tsv, .txt, .xlsx and .parquet.",
        )
    with path.open("rb") as fh:
        head = fh.read(8)
    if head.startswith(b"\xd0\xcf\x11\xe0"):
        raise EngineError(
            "unsupported_format",
            "Legacy .xls or password-protected Office files are not supported. "
            "Save the workbook as an unencrypted .xlsx.",
        )
    if head.startswith(b"PK\x03\x04"):
        actual = SourceFormat.XLSX
    elif head.startswith((b"PAR1", b"PARE")):
        actual = SourceFormat.PARQUET
    else:
        actual = SourceFormat.CSV
    if actual is not claimed:
        raise EngineError(
            "format_mismatch",
            f"The file content looks like {actual.value} but the extension is {ext}.",
        )
    return actual


def inspect_source(
    path: Path,
    fmt: SourceFormat,
    ctx: ExecutionContext,
    *,
    dialect: CsvDialect | None = None,
    xlsx: XlsxOptions | None = None,
) -> SourceInspection:
    if fmt is SourceFormat.CSV:
        return inspect_csv(path, dialect or CsvDialect(), ctx)
    if fmt is SourceFormat.XLSX:
        return inspect_xlsx(path, xlsx or XlsxOptions(), ctx)
    return inspect_parquet(path, ctx)


def import_source(
    path: Path, options: ImportOptions, out_dir: Path, ctx: ExecutionContext
) -> tuple[ImportOutcome, Path, Path | None]:
    if options.format is SourceFormat.CSV:
        return import_csv(path, options, out_dir, ctx)
    if options.format is SourceFormat.XLSX:
        return import_xlsx(path, options, out_dir, ctx)
    return import_parquet(path, options, out_dir, ctx)
