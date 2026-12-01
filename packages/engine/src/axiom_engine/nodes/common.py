"""Helpers shared by built-in nodes: typed literals, schema building, column lookup."""

from __future__ import annotations

import datetime as dt
from decimal import Decimal, InvalidOperation
from typing import Any

from pydantic import BaseModel, ConfigDict

from axiom_engine.contracts.schema import (
    NUMERIC_TYPES,
    TEMPORAL_TYPES,
    ColumnSchema,
    DatasetSchema,
    LogicalType,
    duckdb_type,
    quote_literal,
)
from axiom_engine.execution.registry import NodeError

UUID_RE = r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$"


class StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


def columns_by_name(schema: DatasetSchema) -> dict[str, ColumnSchema]:
    return {c.name: c for c in schema.columns}


def get_column(schema: DatasetSchema, name: str, port: str = "table") -> ColumnSchema:
    col = columns_by_name(schema).get(name)
    if col is None:
        raise NodeError(
            "unknown_column",
            f"Column '{name}' does not exist on input '{port}'.",
            details={"column": name},
        )
    return col


def make_schema(columns: list[ColumnSchema]) -> DatasetSchema:
    try:
        return DatasetSchema(columns=columns)
    except ValueError as exc:
        raise NodeError("invalid_output_schema", str(exc).splitlines()[-1][:300]) from exc


def literal(col: ColumnSchema, value: Any, *, field: str = "value") -> str:
    """Typed SQL literal for comparing with ``col``. Rejects values that do not fit."""
    lt = col.logical_type
    if value is None:
        raise NodeError("invalid_value", "A value is required.", field=field)
    if lt is LogicalType.BOOLEAN:
        if isinstance(value, bool):
            return "true" if value else "false"
        raise NodeError("invalid_value", f"'{col.name}' is boolean; use true/false.", field=field)
    if lt in NUMERIC_TYPES:
        if isinstance(value, bool):
            raise NodeError("invalid_value", f"'{col.name}' is numeric.", field=field)
        try:
            num = Decimal(str(value))
        except InvalidOperation as exc:
            raise NodeError(
                "invalid_value", f"'{col.name}' is numeric; '{value}' is not a number.", field=field
            ) from exc
        if not num.is_finite():
            raise NodeError("invalid_value", "Only finite numbers are allowed.", field=field)
        if lt is LogicalType.INTEGER:
            if num != num.to_integral_value():
                raise NodeError("invalid_value", f"'{col.name}' is an integer column.", field=field)
            return str(int(num))
        target = duckdb_type(col) if lt is LogicalType.DECIMAL else "DOUBLE"
        return f"CAST({quote_literal(str(num))} AS {target})"
    if lt in TEMPORAL_TYPES:
        text = str(value)
        try:
            if lt is LogicalType.DATE:
                dt.date.fromisoformat(text)
            else:
                dt.datetime.fromisoformat(text)
        except ValueError as exc:
            raise NodeError(
                "invalid_value", f"'{col.name}' needs an ISO-8601 value.", field=field
            ) from exc
        return f"CAST({quote_literal(text)} AS {duckdb_type(col)})"
    if not isinstance(value, str):
        raise NodeError(
            "invalid_value", f"'{col.name}' is text; provide a string value.", field=field
        )
    return quote_literal(value)


def same_family(a: ColumnSchema, b: ColumnSchema) -> bool:
    if a.logical_type in NUMERIC_TYPES and b.logical_type in NUMERIC_TYPES:
        return True
    return a.logical_type is b.logical_type
