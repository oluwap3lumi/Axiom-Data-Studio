"""Dataset schema contracts and the logical <-> physical (DuckDB) type mapping."""

from __future__ import annotations

import re
from enum import StrEnum

from pydantic import BaseModel, ConfigDict, Field, model_validator

MAX_COLUMNS = 2000
MAX_COLUMN_NAME_LENGTH = 128
MAX_DECIMAL_PRECISION = 38
RESERVED_PREFIX = "__axiom"  # internal helper columns; never valid user names


class LogicalType(StrEnum):
    """Axiom logical column types (independent of any storage engine)."""

    STRING = "string"
    INTEGER = "integer"  # signed 64-bit
    FLOAT = "float"  # IEEE-754 double; may hold NaN/inf, reported separately
    DECIMAL = "decimal"  # exact fixed-point, requires precision/scale
    BOOLEAN = "boolean"
    DATE = "date"
    TIMESTAMP = "timestamp"  # wall-clock timestamp without zone; zone is never guessed
    TIMESTAMP_TZ = "timestamp_tz"  # absolute instant, stored normalised to UTC


NUMERIC_TYPES = frozenset({LogicalType.INTEGER, LogicalType.FLOAT, LogicalType.DECIMAL})
TEMPORAL_TYPES = frozenset({LogicalType.DATE, LogicalType.TIMESTAMP, LogicalType.TIMESTAMP_TZ})


class ColumnSchema(BaseModel):
    """One column of an immutable dataset version."""

    model_config = ConfigDict(extra="forbid")

    name: str = Field(min_length=1, max_length=MAX_COLUMN_NAME_LENGTH)
    logical_type: LogicalType
    precision: int | None = Field(default=None, ge=1, le=MAX_DECIMAL_PRECISION)
    scale: int | None = Field(default=None, ge=0, le=MAX_DECIMAL_PRECISION)
    unit: str | None = Field(
        default=None, max_length=64, description="User-declared unit; never inferred."
    )
    source_name: str | None = Field(default=None, description="Column name in the source file.")
    source_index: int | None = Field(default=None, ge=0)

    @model_validator(mode="after")
    def _check(self) -> ColumnSchema:
        if self.logical_type is LogicalType.DECIMAL:
            if self.precision is None or self.scale is None:
                raise ValueError("decimal columns require precision and scale")
            if self.scale > self.precision:
                raise ValueError("decimal scale cannot exceed precision")
        elif self.precision is not None or self.scale is not None:
            raise ValueError("precision/scale are only valid for decimal columns")
        if any(ord(ch) < 32 for ch in self.name):
            raise ValueError("column names cannot contain control characters")
        if self.name.casefold().startswith(RESERVED_PREFIX):
            raise ValueError(f"column names starting with '{RESERVED_PREFIX}' are reserved")
        if self.name.strip() != self.name:
            raise ValueError("column names cannot have leading/trailing whitespace")
        return self


class DatasetSchema(BaseModel):
    """Ordered column list. Names are unique case-insensitively (DuckDB semantics)."""

    model_config = ConfigDict(extra="forbid")

    schema_version: int = 1
    columns: list[ColumnSchema] = Field(min_length=1, max_length=MAX_COLUMNS)

    @model_validator(mode="after")
    def _unique_names(self) -> DatasetSchema:
        seen: set[str] = set()
        for col in self.columns:
            key = col.name.casefold()
            if key in seen:
                raise ValueError(f"duplicate column name (case-insensitive): {col.name!r}")
            seen.add(key)
        return self


def duckdb_type(column: ColumnSchema) -> str:
    """Physical DuckDB type for a logical column."""
    match column.logical_type:
        case LogicalType.STRING:
            return "VARCHAR"
        case LogicalType.INTEGER:
            return "BIGINT"
        case LogicalType.FLOAT:
            return "DOUBLE"
        case LogicalType.DECIMAL:
            return f"DECIMAL({column.precision},{column.scale})"
        case LogicalType.BOOLEAN:
            return "BOOLEAN"
        case LogicalType.DATE:
            return "DATE"
        case LogicalType.TIMESTAMP:
            return "TIMESTAMP"
        case LogicalType.TIMESTAMP_TZ:
            return "TIMESTAMPTZ"


_DECIMAL_RE = re.compile(r"^DECIMAL\((\d+),\s*(\d+)\)$")
_INTEGER_NAMES = {"TINYINT", "SMALLINT", "INTEGER", "BIGINT", "UTINYINT", "USMALLINT", "UINTEGER"}


def logical_from_duckdb(type_name: str) -> tuple[LogicalType, int | None, int | None]:
    """Map a DuckDB type name (e.g. from ``sniff_csv``) to a logical type.

    Unknown/unsupported physical types map to ``string`` so that no value is coerced.
    Unsigned 64-bit and 128-bit integers map to ``string`` because they may not fit int64.
    """
    name = type_name.strip().upper()
    if name in _INTEGER_NAMES:
        return LogicalType.INTEGER, None, None
    if name in {"DOUBLE", "FLOAT", "REAL"}:
        return LogicalType.FLOAT, None, None
    if name == "BOOLEAN":
        return LogicalType.BOOLEAN, None, None
    if name == "DATE":
        return LogicalType.DATE, None, None
    if name in {"TIMESTAMP", "TIMESTAMP_NS", "TIMESTAMP_MS", "TIMESTAMP_S"}:
        return LogicalType.TIMESTAMP, None, None
    if name in {"TIMESTAMP WITH TIME ZONE", "TIMESTAMPTZ"}:
        return LogicalType.TIMESTAMP_TZ, None, None
    match = _DECIMAL_RE.match(name)
    if match:
        return LogicalType.DECIMAL, int(match.group(1)), int(match.group(2))
    return LogicalType.STRING, None, None


def quote_ident(name: str) -> str:
    """Quote an identifier for DuckDB SQL (names come from untrusted files)."""
    if "\x00" in name:
        raise ValueError("identifier contains NUL")
    return '"' + name.replace('"', '""') + '"'


def quote_literal(value: str) -> str:
    """Quote a string literal for DuckDB SQL."""
    if "\x00" in value:
        raise ValueError("literal contains NUL")
    return "'" + value.replace("'", "''") + "'"
