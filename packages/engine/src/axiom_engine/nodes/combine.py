"""Combining nodes: transform.join and transform.union."""

from __future__ import annotations

from typing import Any, Literal

import duckdb
from pydantic import Field

from axiom_engine.contracts.envelope import Notice
from axiom_engine.contracts.schema import (
    ColumnSchema,
    DatasetSchema,
    LogicalType,
    duckdb_type,
    quote_ident,
)
from axiom_engine.contracts.workflow import PortType
from axiom_engine.execution.registry import RN, InferResult, NodeError, PortSpec, RelationalNode
from axiom_engine.nodes.common import StrictModel, get_column, make_schema, same_family

Cardinality = Literal["one_to_one", "one_to_many", "many_to_one", "many_to_many"]


class JoinKey(StrictModel):
    left: str
    right: str


class JoinConfig(StrictModel):
    how: Literal["inner", "left", "right", "full", "semi", "anti"]
    keys: list[JoinKey] = Field(min_length=1, max_length=10)
    expect: Cardinality = Field(
        description="Expected relationship between left and right rows (validated at run time)"
    )
    on_violation: Literal["fail", "warn"] = "fail"
    right_suffix: str = Field(
        default="_right", min_length=1, max_length=32, pattern=r"^[A-Za-z0-9_]+$"
    )


class JoinNode(RelationalNode):
    type = "transform.join"
    title = "Join"
    category = "Combine"
    description = (
        "Joins two tables on key columns. Null keys never match. The actual cardinality is "
        "measured on matching keys and compared with the expectation; unintended many-to-many "
        "joins fail by default. Reports matched and unmatched rows on each side."
    )
    inputs = (PortSpec("left", PortType.TABLE), PortSpec("right", PortType.TABLE))
    config_model = JoinConfig

    def _layout(
        self, config: Any, left: DatasetSchema, right: DatasetSchema
    ) -> tuple[list[ColumnSchema], list[str]]:
        """Output columns and their SELECT expressions (l./r. aliases)."""
        for k in config.keys:
            lc, rc = get_column(left, k.left, "left"), get_column(right, k.right, "right")
            if not same_family(lc, rc):
                raise NodeError(
                    "join_key_type_mismatch",
                    f"Key '{k.left}' ({lc.logical_type.value}) cannot be compared with "
                    f"'{k.right}' ({rc.logical_type.value}).",
                    field="keys",
                )
        cols: list[ColumnSchema] = []
        exprs: list[str] = []
        merged = {k.left for k in config.keys if k.left == k.right}
        for c in left.columns:
            cols.append(c)
            if c.name in merged and config.how in ("right", "full"):
                exprs.append(
                    f"coalesce(l.{quote_ident(c.name)}, r.{quote_ident(c.name)}) AS "
                    f"{quote_ident(c.name)}"
                )
            else:
                exprs.append(f"l.{quote_ident(c.name)}")
        if config.how in ("semi", "anti"):
            return cols, exprs
        taken = {c.name.casefold() for c in cols}
        for c in right.columns:
            if c.name in merged:
                continue
            name = c.name if c.name.casefold() not in taken else c.name + config.right_suffix
            if name.casefold() in taken:
                raise NodeError(
                    "column_name_collision",
                    f"Column '{name}' exists on both sides even after the suffix.",
                )
            taken.add(name.casefold())
            cols.append(ColumnSchema.model_validate({**c.model_dump(), "name": name}))
            exprs.append(f"r.{quote_ident(c.name)} AS {quote_ident(name)}")
        return cols, exprs

    def infer(self, config: Any, inputs: dict[str, DatasetSchema]) -> InferResult:
        cols, _ = self._layout(config, inputs["left"], inputs["right"])
        warnings = []
        for k in config.keys:
            if get_column(inputs["left"], k.left).logical_type is LogicalType.FLOAT:
                warnings.append(
                    Notice(
                        code="float_join_key",
                        message="Joining on floating-point values can miss matches.",
                        column=k.left,
                    )
                )
        return InferResult(outputs={"table": make_schema(cols)}, warnings=warnings)

    def _on(self, config: Any) -> str:
        return " AND ".join(
            f"l.{quote_ident(k.left)} = r.{quote_ident(k.right)}" for k in config.keys
        )

    def sql(self, config: Any, inputs: dict[str, str], schemas: dict[str, DatasetSchema]) -> str:
        _, exprs = self._layout(config, schemas["left"], schemas["right"])
        left, right = inputs["left"], inputs["right"]
        if config.how in ("semi", "anti"):
            neg = "NOT " if config.how == "anti" else ""
            return (
                f"SELECT {', '.join(exprs)}, l.{RN} AS {RN} FROM {left} l WHERE {neg}EXISTS "
                f"(SELECT 1 FROM {right} r WHERE {self._on(config)})"
            )
        kind = {"inner": "INNER", "left": "LEFT", "right": "RIGHT", "full": "FULL"}[config.how]
        return (
            f"SELECT {', '.join(exprs)}, row_number() OVER (ORDER BY l.{RN} NULLS LAST, r.{RN} "
            f"NULLS LAST) AS {RN} "
            f"FROM {left} l {kind} JOIN {right} r ON {self._on(config)}"
        )

    def check(
        self,
        con: duckdb.DuckDBPyConnection,
        config: Any,
        views: dict[str, str],
        schemas: dict[str, DatasetSchema],
    ) -> tuple[dict[str, Any], list[Notice]]:
        lk = [quote_ident(k.left) for k in config.keys]
        rk = [quote_ident(k.right) for k in config.keys]
        l_nonnull = " AND ".join(f"{k} IS NOT NULL" for k in lk)
        r_nonnull = " AND ".join(f"{k} IS NOT NULL" for k in rk)
        left, right = views["left"], views["right"]
        on = self._on(config)
        stats = con.execute(
            f"""
            WITH lc AS (SELECT {", ".join(f"{k} AS k{i}" for i, k in enumerate(lk))}, count(*) AS n
                        FROM {left} WHERE {l_nonnull} GROUP BY ALL),
                 rc AS (SELECT {", ".join(f"{k} AS k{i}" for i, k in enumerate(rk))}, count(*) AS n
                        FROM {right} WHERE {r_nonnull} GROUP BY ALL),
                 m AS (SELECT lc.n AS ln, rc.n AS rn FROM lc JOIN rc ON
                       {" AND ".join(f"lc.k{i} = rc.k{i}" for i in range(len(lk)))})
            SELECT
              (SELECT count(*) FROM {left}), (SELECT count(*) FROM {right}),
              (SELECT count(*) FROM {left} WHERE NOT ({l_nonnull})),
              (SELECT count(*) FROM {right} WHERE NOT ({r_nonnull})),
              (SELECT count(*) FROM m WHERE ln > 1), (SELECT count(*) FROM m WHERE rn > 1),
              (SELECT count(*) FROM m WHERE ln > 1 AND rn > 1),
              (SELECT count(*) FROM {left} l WHERE EXISTS (SELECT 1 FROM {right} r WHERE {on})),
              (SELECT count(*) FROM {right} r WHERE EXISTS (SELECT 1 FROM {left} l WHERE {on})),
              (SELECT coalesce(sum(ln * rn), 0) FROM m)
            """
        ).fetchone()
        assert stats is not None  # noqa: S101 - a scalar SELECT always returns one row
        (l_rows, r_rows, l_null, r_null, l_dup, r_dup, mm, l_matched, r_matched, pairs) = (
            int(v) for v in stats
        )
        left_many, right_many = l_dup > 0, r_dup > 0
        actual = {
            (False, False): "one_to_one",
            (False, True): "one_to_many",
            (True, False): "many_to_one",
            (True, True): "many_to_many",
        }[(left_many, right_many)]
        diag: dict[str, Any] = {
            "left_rows": l_rows,
            "right_rows": r_rows,
            "left_null_key_rows": l_null,
            "right_null_key_rows": r_null,
            "left_rows_matched": l_matched,
            "left_rows_unmatched": l_rows - l_matched,
            "right_rows_matched": r_matched,
            "right_rows_unmatched": r_rows - r_matched,
            "matched_pairs": pairs,
            "matching_keys_duplicated_left": l_dup,
            "matching_keys_duplicated_right": r_dup,
            "matching_keys_many_to_many": mm,
            "expected_cardinality": config.expect,
            "actual_cardinality": actual,
        }
        warnings: list[Notice] = []
        if l_null or r_null:
            warnings.append(
                Notice(
                    code="null_join_keys",
                    message=(
                        f"{l_null} left and {r_null} right row(s) have null keys and never match."
                    ),
                )
            )
        if config.how in ("semi", "anti"):
            return diag, warnings
        allowed_left_many = config.expect in ("many_to_one", "many_to_many")
        allowed_right_many = config.expect in ("one_to_many", "many_to_many")
        violation = (left_many and not allowed_left_many) or (right_many and not allowed_right_many)
        if violation:
            if mm and config.expect != "many_to_many":
                # Some key value is duplicated on BOTH sides: per-key fan-out.
                code = "join_many_to_many"
                message = (
                    f"Unintended many-to-many join: {mm} key value(s) are duplicated on both "
                    "sides, so their rows multiply."
                )
            else:
                code = "join_cardinality_violation"
                sides = []
                if left_many and not allowed_left_many:
                    sides.append(f"{l_dup} matching key value(s) repeat on the left")
                if right_many and not allowed_right_many:
                    sides.append(f"{r_dup} matching key value(s) repeat on the right")
                message = (
                    f"Expected {config.expect}: {' and '.join(sides)}; matched rows would be "
                    "duplicated."
                )
            if config.on_violation == "fail":
                raise NodeError(code, message, details=diag)
            warnings.append(Notice(code=code, message=message))
        return diag, warnings


class UnionConfig(StrictModel):
    distinct: bool = Field(
        default=False, description="Remove exact duplicate rows (keeps first occurrence)"
    )


class UnionNode(RelationalNode):
    type = "transform.union"
    title = "Append tables"
    category = "Combine"
    description = (
        "Stacks 'top' then 'bottom'. Columns are matched by name; both inputs must have the same "
        "column names with identical types and units (integer + float widens to float)."
    )
    inputs = (PortSpec("top", PortType.TABLE), PortSpec("bottom", PortType.TABLE))
    config_model = UnionConfig

    def infer(self, config: Any, inputs: dict[str, DatasetSchema]) -> InferResult:
        top, bottom = inputs["top"], inputs["bottom"]
        b = {c.name: c for c in bottom.columns}
        missing = sorted(set(b) ^ {c.name for c in top.columns})
        if missing:
            raise NodeError(
                "union_columns_mismatch",
                f"Columns differ between inputs: {', '.join(missing[:10])}.",
            )
        cols: list[ColumnSchema] = []
        warnings: list[Notice] = []
        for c in top.columns:
            other = b[c.name]
            if (c.unit or None) != (other.unit or None):
                raise NodeError(
                    "union_unit_mismatch",
                    f"Column '{c.name}' has different units ({c.unit} vs {other.unit}).",
                )
            if c.logical_type is other.logical_type and (c.precision, c.scale) == (
                other.precision,
                other.scale,
            ):
                cols.append(c)
            elif {c.logical_type, other.logical_type} == {LogicalType.INTEGER, LogicalType.FLOAT}:
                cols.append(c.model_copy(update={"logical_type": LogicalType.FLOAT}))
                warnings.append(
                    Notice(
                        code="widened_to_float",
                        message="Integer and float values were combined as float.",
                        column=c.name,
                    )
                )
            else:
                raise NodeError("union_type_mismatch", f"Column '{c.name}' has incompatible types.")
        return InferResult(outputs={"table": make_schema(cols)}, warnings=warnings)

    def sql(self, config: Any, inputs: dict[str, str], schemas: dict[str, DatasetSchema]) -> str:
        out = self.infer(config, schemas).outputs["table"]
        cols = ", ".join(
            f"CAST({quote_ident(c.name)} AS {duckdb_type(c)}) AS {quote_ident(c.name)}"
            for c in out.columns
        )
        stacked = (
            f"SELECT {cols}, 0 AS __axiom_src, {RN} AS __axiom_orig FROM {inputs['top']} UNION ALL "
            f"SELECT {cols}, 1 AS __axiom_src, {RN} AS __axiom_orig FROM {inputs['bottom']}"
        )
        names = ", ".join(quote_ident(c.name) for c in out.columns)
        ranked = (
            f"SELECT *, row_number() OVER (ORDER BY __axiom_src, __axiom_orig) AS {RN} FROM "
            f"({stacked})"
        )
        if config.distinct:
            ranked = (
                f"SELECT * FROM (SELECT *, row_number() OVER (PARTITION BY {names} ORDER BY {RN}) "
                "AS __axiom_k "
                f"FROM ({ranked})) WHERE __axiom_k = 1"
            )
        return f"SELECT {names}, {RN} FROM ({ranked})"
