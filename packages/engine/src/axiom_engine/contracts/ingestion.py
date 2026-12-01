"""Ingestion contracts: source formats, CSV/XLSX options, inspection results, import outcomes."""

from __future__ import annotations

from enum import StrEnum

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from axiom_engine.contracts.envelope import Notice
from axiom_engine.contracts.schema import (
    MAX_COLUMN_NAME_LENGTH,
    MAX_COLUMNS,
    MAX_DECIMAL_PRECISION,
    ColumnSchema,
    DatasetSchema,
    LogicalType,
)

SUPPORTED_ENCODINGS = ("utf-8", "utf-16", "latin-1")
MAX_SAMPLE_ROWS = 50
MAX_REJECT_EVIDENCE = 1000


class CsvEncoding(StrEnum):
    UTF8 = "utf-8"
    UTF16 = "utf-16"
    LATIN1 = "latin-1"


class SourceFormat(StrEnum):
    CSV = "csv"
    XLSX = "xlsx"
    PARQUET = "parquet"


class OnRowError(StrEnum):
    """What to do when a row cannot be parsed or cast to the declared schema."""

    REJECT_ROWS = "reject_rows"  # exclude the row, keep line-numbered evidence, warn
    FAIL = "fail"  # fail the import; no snapshot is created


def _single_char(value: str | None, field: str) -> str | None:
    if value is None:
        return None
    if len(value) != 1 or value in {"\r", "\n", "\x00"}:
        raise ValueError(f"{field} must be a single printable character")
    return value


class CsvDialect(BaseModel):
    """CSV parsing options. ``None`` means 'detect' during inspection."""

    model_config = ConfigDict(extra="forbid")

    encoding: CsvEncoding = CsvEncoding.UTF8
    delimiter: str | None = None
    quote: str | None = None
    escape: str | None = None
    has_header: bool | None = None
    skip_rows: int | None = Field(
        default=None,
        ge=0,
        le=10_000,
        description="Leading lines before the header to skip. None = detect during inspection.",
    )
    null_tokens: list[str] = Field(
        default_factory=lambda: [""],
        max_length=20,
        description="Exact cell values treated as missing. Default: empty cell only.",
    )
    date_format: str | None = Field(default=None, max_length=64)
    timestamp_format: str | None = Field(default=None, max_length=64)

    @field_validator("delimiter")
    @classmethod
    def _delim(cls, v: str | None) -> str | None:
        return _single_char(v, "delimiter")

    @field_validator("quote")
    @classmethod
    def _quote(cls, v: str | None) -> str | None:
        return _single_char(v, "quote")

    @field_validator("escape")
    @classmethod
    def _escape(cls, v: str | None) -> str | None:
        return _single_char(v, "escape")

    @field_validator("null_tokens")
    @classmethod
    def _nulls(cls, v: list[str]) -> list[str]:
        for token in v:
            if len(token) > 32 or "\x00" in token:
                raise ValueError("null tokens must be at most 32 characters, without NUL")
        return v


class XlsxOptions(BaseModel):
    """Worksheet selection. Only cached cell values are read; formulas are never evaluated."""

    model_config = ConfigDict(extra="forbid")

    sheet: str | None = Field(default=None, max_length=31, description="None = first sheet")
    header_row: int = Field(default=1, ge=1, le=1000, description="1-based header row")


class InspectedColumn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    index: int
    source_name: str
    suggested_name: str
    detected_physical_type: str
    suggested_type: LogicalType
    precision: int | None = None
    scale: int | None = None


class SourceInspection(BaseModel):
    """Inspection result: resolved reading options, suggested schema and a raw text sample."""

    model_config = ConfigDict(extra="forbid")

    format: SourceFormat
    dialect: CsvDialect | None = Field(default=None, description="CSV only")
    xlsx: XlsxOptions | None = Field(default=None, description="XLSX only (resolved sheet)")
    sheets: list[str] = Field(default_factory=list, description="XLSX worksheet names")
    total_rows: int | None = Field(default=None, description="Known row count (Parquet)")
    columns: list[InspectedColumn]
    sample_rows: list[list[str | None]] = Field(
        description="First rows as raw text (no type casting), bounded."
    )
    sample_row_count: int
    inference_note: str
    warnings: list[Notice] = Field(default_factory=list)


class ColumnSpec(BaseModel):
    """User-confirmed mapping for one source column (positional)."""

    model_config = ConfigDict(extra="forbid")

    source_index: int = Field(ge=0, lt=MAX_COLUMNS)
    name: str = Field(min_length=1, max_length=MAX_COLUMN_NAME_LENGTH)
    logical_type: LogicalType
    precision: int | None = Field(default=None, ge=1, le=MAX_DECIMAL_PRECISION)
    scale: int | None = Field(default=None, ge=0, le=MAX_DECIMAL_PRECISION)
    unit: str | None = Field(default=None, max_length=64)
    include: bool = True


class ImportOptions(BaseModel):
    """Fully resolved options for an import. Every source column must be listed in order."""

    model_config = ConfigDict(extra="forbid")

    format: SourceFormat = SourceFormat.CSV
    dialect: CsvDialect | None = None
    xlsx: XlsxOptions | None = None
    columns: list[ColumnSpec] = Field(min_length=1, max_length=MAX_COLUMNS)
    on_row_error: OnRowError = OnRowError.REJECT_ROWS

    @model_validator(mode="after")
    def _check(self) -> ImportOptions:
        if self.format is SourceFormat.CSV:
            d = self.dialect
            if d is None or d.delimiter is None or d.quote is None or d.has_header is None:
                raise ValueError("CSV import requires resolved delimiter, quote and has_header")
        elif self.dialect is not None:
            raise ValueError("dialect is only valid for CSV")
        if self.format is SourceFormat.XLSX:
            if self.xlsx is None or self.xlsx.sheet is None:
                raise ValueError("XLSX import requires a resolved sheet")
        elif self.xlsx is not None:
            raise ValueError("xlsx options are only valid for XLSX")
        indexes = [c.source_index for c in self.columns]
        if indexes != list(range(len(self.columns))):
            raise ValueError("columns must list every source column in source order")
        if not any(c.include for c in self.columns):
            raise ValueError("at least one column must be included")
        # Validates names/types/decimal params and case-insensitive uniqueness.
        self.target_schema()
        return self

    def target_schema(self) -> DatasetSchema:
        return DatasetSchema(
            columns=[
                ColumnSchema(
                    name=c.name,
                    logical_type=c.logical_type,
                    precision=c.precision,
                    scale=c.scale,
                    unit=c.unit,
                    source_index=c.source_index,
                )
                for c in self.columns
                if c.include
            ]
        )


class RejectedRow(BaseModel):
    """Evidence for one rejected source record. Stored locally as an artifact, never logged.

    ``line`` is a 1-based location whose meaning depends on the format (see
    ``ImportOutcome.location_label``): CSV physical line, worksheet row, or Parquet row.
    """

    model_config = ConfigDict(extra="forbid")

    line: int | None
    column: str | None
    error_type: str
    message: str
    raw_line: str | None


class ImportOutcome(BaseModel):
    """What an import produced. File locations are local to the caller's staging area."""

    model_config = ConfigDict(extra="forbid")

    dataset_schema: DatasetSchema
    row_count: int
    rejected_line_count: int
    reject_evidence_truncated: bool
    location_label: str = "1-based physical line in the source file, header included"
    warnings: list[Notice]
    engine_versions: dict[str, str]
