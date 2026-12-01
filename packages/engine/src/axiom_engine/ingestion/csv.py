"""CSV inspection and import into an immutable Parquet snapshot.

Parsing is performed by DuckDB's CSV reader. Rows that cannot be parsed or cast to the
confirmed schema are *never silently dropped*: they are counted per source line and kept
as capped evidence (``rejects.json``). With ``on_row_error=fail`` any rejection fails the
import and no snapshot is produced.

DuckDB error messages can contain raw cell values, so they are never propagated into
exception messages or logs; only stable codes, counts and line numbers are.
"""

from __future__ import annotations

from collections.abc import Sequence
from pathlib import Path

import duckdb

from axiom_engine.contracts.envelope import Notice
from axiom_engine.contracts.ingestion import (
    MAX_REJECT_EVIDENCE,
    MAX_SAMPLE_ROWS,
    CsvDialect,
    CsvEncoding,
    ImportOptions,
    ImportOutcome,
    InspectedColumn,
    RejectedRow,
    SourceFormat,
    SourceInspection,
)
from axiom_engine.contracts.schema import (
    MAX_COLUMN_NAME_LENGTH,
    MAX_COLUMNS,
    RESERVED_PREFIX,
    ColumnSchema,
    LogicalType,
    duckdb_type,
    logical_from_duckdb,
    quote_ident,
    quote_literal,
)
from axiom_engine.errors import EngineError
from axiom_engine.execution.context import ExecutionContext
from axiom_engine.ingestion.common import CSV_LOCATION, finalize_import

SNIFF_SAMPLE_ROWS = 20480
_PROBE_BYTES = 64 * 1024
_EMPTY = "(empty)"


def _probe(path: Path, dialect: CsvDialect) -> tuple[CsvDialect, list[Notice]]:
    """Cheap byte-level checks before handing the file to the CSV parser."""
    warnings: list[Notice] = []
    with path.open("rb") as fh:
        head = fh.read(_PROBE_BYTES)
    if not head.strip():
        raise EngineError("empty_file", "The file is empty.")
    if head.startswith(b"PK\x03\x04"):
        raise EngineError(
            "unsupported_format",
            "The file looks like a ZIP container (e.g. XLSX). Only CSV import is implemented.",
        )
    if head.startswith(b"PAR1"):
        raise EngineError(
            "unsupported_format",
            "The file looks like Parquet. Only CSV import is implemented.",
        )
    if head.startswith((b"\xff\xfe", b"\xfe\xff")):
        if dialect.encoding is not CsvEncoding.UTF16:
            dialect = dialect.model_copy(update={"encoding": CsvEncoding.UTF16})
            warnings.append(
                Notice(code="encoding_detected", message="UTF-16 byte order mark detected.")
            )
    elif b"\x00" in head:
        raise EngineError(
            "binary_file", "The file contains NUL bytes and does not look like text CSV."
        )
    elif dialect.encoding is CsvEncoding.UTF8:
        try:
            head.decode("utf-8")
        except UnicodeDecodeError as exc:
            if exc.start < len(head) - 4:  # ignore a multi-byte char cut at the probe end
                warnings.append(
                    Notice(
                        code="invalid_utf8",
                        message="The file is not valid UTF-8. If it was exported from a "
                        "legacy system, try the latin-1 encoding.",
                    )
                )
    return dialect, warnings


def _reader_args(dialect: CsvDialect, *, for_sniff: bool = False) -> list[str]:
    args = [f"encoding={quote_literal(dialect.encoding.value)}"]
    if dialect.delimiter is not None:
        args.append(f"delim={quote_literal(dialect.delimiter)}")
    if dialect.quote is not None:
        args.append(f"quote={quote_literal(dialect.quote)}")
    if dialect.escape is not None:
        args.append(f"escape={quote_literal(dialect.escape)}")
    if dialect.has_header is not None:
        args.append(f"header={'true' if dialect.has_header else 'false'}")
    if dialect.skip_rows is not None:
        args.append(f"skip={int(dialect.skip_rows)}")
    if not for_sniff:
        nulls = ", ".join(quote_literal(t) for t in dialect.null_tokens) or "''"
        args.append(f"nullstr=[{nulls}]")
    if dialect.date_format is not None:
        args.append(f"dateformat={quote_literal(dialect.date_format)}")
    if dialect.timestamp_format is not None:
        args.append(f"timestampformat={quote_literal(dialect.timestamp_format)}")
    return args


def suggest_names(raw: list[str]) -> list[str]:
    names: list[str] = []
    seen: set[str] = set()
    for i, name in enumerate(raw):
        base = "".join(ch for ch in name.strip() if ord(ch) >= 32)[:MAX_COLUMN_NAME_LENGTH]
        if not base or base.casefold().startswith(RESERVED_PREFIX):
            base = f"column_{i + 1}"
        candidate, n = base, 2
        while candidate.casefold() in seen:
            suffix = f"_{n}"
            candidate = base[: MAX_COLUMN_NAME_LENGTH - len(suffix)] + suffix
            n += 1
        seen.add(candidate.casefold())
        names.append(candidate)
    return names


def inspect_csv(path: Path, dialect: CsvDialect, ctx: ExecutionContext) -> SourceInspection:
    """Detect dialect and suggest a schema from a bounded sample. Does not modify the file."""
    dialect, warnings = _probe(path, dialect)
    file_lit = quote_literal(str(path))
    with ctx.connect() as con:
        base_args = [file_lit, *_reader_args(dialect, for_sniff=True)]
        base_args.append(f"sample_size={SNIFF_SAMPLE_ROWS}")
        sniff_sql = (
            "SELECT Delimiter, Quote, Escape, HasHeader, Columns, DateFormat, "
            "TimestampFormat, SkipRows FROM sniff_csv({args})"
        )
        row = None
        try:  # strict sniff first: best type inference on well-formed files
            row = con.execute(sniff_sql.format(args=", ".join(base_args))).fetchone()
        except duckdb.InterruptException:
            raise
        except duckdb.Error:
            row = None
        if row is None or len(row[4] or []) <= 1:
            # Inconsistent rows defeat strict dialect detection. A tolerant sniff skips
            # them for detection only; every row is still validated during import.
            try:
                tolerant = con.execute(
                    sniff_sql.format(args=", ".join([*base_args, "ignore_errors=true"]))
                ).fetchone()
            except duckdb.InterruptException:
                raise
            except duckdb.Error as exc:
                if row is None:
                    raise EngineError(
                        "csv_unreadable",
                        "The file could not be parsed as CSV with the selected options.",
                    ) from exc
                tolerant = None
            if tolerant is not None and (row is None or len(tolerant[4] or []) > 1):
                row = tolerant
                warnings.append(
                    Notice(
                        code="inconsistent_rows",
                        message="Some rows do not match the detected structure or encoding. "
                        "Suggested types are conservative; non-conforming rows will be "
                        "rejected with evidence during import.",
                    )
                )
        if row is None:
            raise EngineError("csv_unreadable", "The CSV sniffer returned no result.")
        delim, quote, escape, has_header, columns, date_fmt, ts_fmt, skip_rows = row
        if not columns:
            raise EngineError("csv_unreadable", "No columns were detected.")
        if len(columns) > MAX_COLUMNS:
            raise EngineError("too_many_columns", f"The file has more than {MAX_COLUMNS} columns.")
        resolved = dialect.model_copy(
            update={
                "delimiter": dialect.delimiter or delim,
                "quote": dialect.quote or (quote if quote and quote != _EMPTY else '"'),
                "escape": dialect.escape or (escape if escape and escape != _EMPTY else None),
                "has_header": dialect.has_header
                if dialect.has_header is not None
                else bool(has_header),
                "skip_rows": dialect.skip_rows
                if dialect.skip_rows is not None
                else int(skip_rows or 0),
                "date_format": dialect.date_format or date_fmt or None,
                "timestamp_format": dialect.timestamp_format or ts_fmt or None,
            }
        )
        ctx.check_cancelled()
        try:
            sample = con.execute(
                f"SELECT * FROM read_csv({', '.join([file_lit, *_reader_args(resolved)])}, "
                f"all_varchar=true, ignore_errors=true) LIMIT {MAX_SAMPLE_ROWS}"
            ).fetchall()
        except duckdb.Error as exc:
            raise EngineError(
                "csv_unreadable", "Sample rows could not be read with the detected dialect."
            ) from exc

    raw_names = [str(c["name"]) for c in columns]
    suggested = suggest_names(raw_names)
    inspected: list[InspectedColumn] = []
    for i, col in enumerate(columns):
        logical, precision, scale = logical_from_duckdb(str(col["type"]))
        inspected.append(
            InspectedColumn(
                index=i,
                source_name=raw_names[i],
                suggested_name=suggested[i],
                detected_physical_type=str(col["type"]),
                suggested_type=logical,
                precision=precision,
                scale=scale,
            )
        )
        if logical is LogicalType.TIMESTAMP_TZ:
            warnings.append(
                Notice(
                    code="timestamp_offset_policy",
                    message="Values without an explicit UTC offset will be interpreted as UTC.",
                    column=suggested[i],
                )
            )
    if resolved.skip_rows:
        warnings.append(
            Notice(
                code="leading_lines_skipped",
                message=f"{resolved.skip_rows} line(s) before the header will be skipped. "
                "Adjust 'skip leading lines' if this is wrong.",
            )
        )
    if any(raw.strip() != name for raw, name in zip(raw_names, suggested, strict=True)):
        warnings.append(
            Notice(
                code="names_adjusted",
                message="Some header names were empty, duplicated or padded; "
                "suggested names were adjusted. Review before importing.",
            )
        )
    return SourceInspection(
        format=SourceFormat.CSV,
        dialect=resolved,
        columns=inspected,
        sample_rows=[[None if v is None else str(v) for v in r] for r in sample],
        sample_row_count=len(sample),
        inference_note=(
            f"Dialect and types were suggested by DuckDB's CSV sniffer from up to "
            f"{SNIFF_SAMPLE_ROWS:,} rows. Every row is validated against the confirmed "
            "schema during import; rows that fail are rejected with evidence."
        ),
        warnings=warnings,
    )


def _map_line(line: object, line_map: Sequence[int] | None) -> int | None:
    if line is None:
        return None
    n = int(str(line))
    if line_map is None:
        return n
    return line_map[n - 1] if 0 < n <= len(line_map) else None


def _source_column_count(con: duckdb.DuckDBPyConnection, file_lit: str, dialect: CsvDialect) -> int:
    args = ", ".join([file_lit, *_reader_args(dialect)])
    try:
        rows = con.execute(
            f"DESCRIBE SELECT * FROM read_csv({args}, all_varchar=true, ignore_errors=true)"
        ).fetchall()
    except duckdb.Error as exc:
        raise EngineError("csv_unreadable", "The file could not be parsed as CSV.") from exc
    return len(rows)


def import_csv(
    path: Path,
    options: ImportOptions,
    out_dir: Path,
    ctx: ExecutionContext,
    *,
    line_map: Sequence[int] | None = None,
    location_label: str = CSV_LOCATION,
) -> tuple[ImportOutcome, Path, Path | None]:
    """Validate every row against the confirmed schema and write a Parquet snapshot.

    Returns the outcome, the normalized Parquet path and (if any rows were rejected) the
    path of the rejection evidence JSON. Both files live in ``out_dir``; committing them
    to the artifact store is the caller's responsibility. ``line_map`` translates physical
    CSV lines to source locations (used when the CSV was derived from a worksheet).
    """
    if options.dialect is None:
        raise EngineError("invalid_options", "CSV import requires a dialect.")
    dialect, warnings = _probe(path, options.dialect)
    if dialect.encoding is not options.dialect.encoding:
        raise EngineError(
            "encoding_mismatch",
            "The file has a UTF-16 byte order mark but a different encoding was selected.",
        )
    out_dir.mkdir(parents=True, exist_ok=True)
    parquet_path = out_dir / "normalized.parquet"
    rejects_path = out_dir / "rejects.json"
    file_lit = quote_literal(str(path))

    with ctx.connect() as con:
        con.execute("SET TimeZone = 'UTC'")
        n_source = _source_column_count(con, file_lit, dialect)
        if n_source != len(options.columns):
            raise EngineError(
                "column_count_mismatch",
                f"The file has {n_source} columns but {len(options.columns)} were configured.",
                {"source_columns": n_source, "configured_columns": len(options.columns)},
            )
        # Internal positional names keep untrusted header text out of the reader call.
        col_types: list[str] = []
        select_parts: list[str] = []
        internal_to_name: dict[str, str] = {}
        for spec in options.columns:
            internal = f"c{spec.source_index}"
            internal_to_name[internal] = spec.name
            if spec.include:
                physical = duckdb_type(
                    ColumnSchema(
                        name=spec.name,
                        logical_type=spec.logical_type,
                        precision=spec.precision,
                        scale=spec.scale,
                    )
                )
                select_parts.append(f"{internal} AS {quote_ident(spec.name)}")
            else:
                physical = "VARCHAR"
            col_types.append(f"{quote_literal(internal)}: {quote_literal(physical)}")
        reader = (
            f"read_csv({', '.join([file_lit, *_reader_args(dialect)])}, auto_detect=false, "
            f"columns={{{', '.join(col_types)}}}, store_rejects=true)"
        )
        ctx.check_cancelled()
        try:
            con.execute(
                f"COPY (SELECT {', '.join(select_parts)} FROM {reader}) "
                f"TO {quote_literal(str(parquet_path))} (FORMAT parquet, COMPRESSION zstd)"
            )
        except duckdb.InterruptException:
            raise
        except duckdb.Error as exc:
            raise EngineError(
                "csv_import_failed", "The CSV could not be converted with the given options."
            ) from exc
        ctx.check_cancelled()

        count_row = con.execute("SELECT count(DISTINCT line) FROM reject_errors").fetchone()
        rejected = int(count_row[0]) if count_row else 0
        evidence: list[RejectedRow] = []
        if rejected:
            rows = con.execute(
                "SELECT line, column_name, CAST(error_type AS VARCHAR), error_message, csv_line "
                f"FROM reject_errors ORDER BY line, column_idx LIMIT {MAX_REJECT_EVIDENCE}"
            ).fetchall()
            for line, column, error_type, message, raw_line in rows:
                text = str(message)
                for internal, user_name in internal_to_name.items():
                    text = text.replace(f'column "{internal}"', f"column {user_name!r}")
                evidence.append(
                    RejectedRow(
                        line=_map_line(line, line_map),
                        column=internal_to_name.get(str(column)) if column else None,
                        error_type=str(error_type),
                        message=text,
                        raw_line=None if raw_line is None else str(raw_line).strip("\r\n"),
                    )
                )
        total_row = con.execute(
            f"SELECT count(*) FROM read_parquet({quote_literal(str(parquet_path))})"
        ).fetchone()
        row_count = int(total_row[0]) if total_row else 0

    return finalize_import(
        options=options,
        rejected=rejected,
        evidence=evidence,
        row_count=row_count,
        warnings=warnings,
        parquet_path=parquet_path,
        rejects_path=rejects_path,
        location_label=location_label,
    )
