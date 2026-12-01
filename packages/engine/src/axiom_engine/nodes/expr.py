"""Safe expression language for derived columns.

Expressions are parsed with :mod:`ast` in ``eval`` mode and **never evaluated by Python**.
Only an explicit allowlist of node types and functions is accepted; everything else
(attributes, subscripts, lambdas, comprehensions, keyword arguments, f-strings, …) is
rejected. Accepted trees are compiled to DuckDB SQL with quoted identifiers and literals.

Semantics: ``/`` is true division and a zero denominator yields null (counted and
reported), never infinity. ``%`` likewise. Comparisons with null are null (SQL).
Columns: bare names (``amount``) or ``col("name with spaces")``.
"""

from __future__ import annotations

import ast
from dataclasses import dataclass, field

from axiom_engine.contracts.schema import DatasetSchema, quote_ident, quote_literal
from axiom_engine.execution.registry import NodeError

MAX_EXPRESSION_LENGTH = 2000
MAX_DEPTH = 40

# name -> (min_args, max_args, SQL template using {0}, {1}, ...; or None for special)
FUNCTIONS: dict[str, tuple[int, int, str | None]] = {
    "abs": (1, 1, "abs({0})"),
    "round": (1, 2, None),
    "floor": (1, 1, "floor({0})"),
    "ceil": (1, 1, "ceil({0})"),
    "lower": (1, 1, "lower({0})"),
    "upper": (1, 1, "upper({0})"),
    "trim": (1, 1, "trim({0})"),
    "length": (1, 1, "length({0})"),
    "concat": (1, 20, None),
    "substr": (2, 3, None),
    "coalesce": (2, 10, None),
    "is_null": (1, 1, "({0} IS NULL)"),
    "year": (1, 1, "year({0})"),
    "month": (1, 1, "month({0})"),
    "day": (1, 1, "day({0})"),
    "date_diff_days": (2, 2, "date_diff('day', {0}, {1})"),
    "to_text": (1, 1, "CAST({0} AS VARCHAR)"),
}

_BINOPS = {ast.Add: "+", ast.Sub: "-", ast.Mult: "*"}
_CMPOPS = {ast.Eq: "=", ast.NotEq: "<>", ast.Lt: "<", ast.LtE: "<=", ast.Gt: ">", ast.GtE: ">="}


@dataclass
class Compiled:
    sql: str
    columns: set[str] = field(default_factory=set)
    divisors: list[str] = field(default_factory=list)
    units: set[str | None] = field(default_factory=set)
    unit_ops: bool = False  # multiplication/division involved unit-bearing operands


class _Compiler:
    def __init__(self, schema: DatasetSchema) -> None:
        self.cols = {c.name: c for c in schema.columns}
        self.out = Compiled(sql="")

    def fail(self, node: ast.AST, message: str) -> NodeError:
        col = getattr(node, "col_offset", None)
        where = f" (at character {col + 1})" if isinstance(col, int) else ""
        return NodeError("invalid_expression", message + where, field="expression")

    def column(self, name: str, node: ast.AST) -> tuple[str, str | None]:
        col = self.cols.get(name)
        if col is None:
            raise self.fail(node, f"Unknown column '{name}'")
        self.out.columns.add(name)
        return quote_ident(name), col.unit

    def visit(self, node: ast.AST, depth: int = 0) -> tuple[str, str | None]:
        """Return (sql, unit). Unit is the dimension carried by +/- arithmetic, if any."""
        if depth > MAX_DEPTH:
            raise self.fail(node, "Expression is nested too deeply")
        d = depth + 1
        if isinstance(node, ast.Constant):
            v = node.value
            if v is None:
                return "NULL", None
            if isinstance(v, bool):
                return ("true" if v else "false"), None
            if isinstance(v, int):
                return str(v), None
            if isinstance(v, float):
                return f"CAST({v!r} AS DOUBLE)", None
            if isinstance(v, str):
                return quote_literal(v), None
            raise self.fail(node, "Unsupported constant")
        if isinstance(node, ast.Name):
            if node.id in ("true", "false"):
                return node.id, None
            return self.column(node.id, node)
        if isinstance(node, ast.UnaryOp):
            inner, unit = self.visit(node.operand, d)
            if isinstance(node.op, ast.USub):
                return f"(-{inner})", unit
            if isinstance(node.op, ast.UAdd):
                return inner, unit
            if isinstance(node.op, ast.Not):
                return f"(NOT {inner})", None
            raise self.fail(node, "Unsupported unary operator")
        if isinstance(node, ast.BinOp):
            left, lu = self.visit(node.left, d)
            right, ru = self.visit(node.right, d)
            op = type(node.op)
            if op in (ast.Add, ast.Sub):
                if lu and ru and lu != ru:
                    raise self.fail(
                        node, f"Cannot add or subtract values in different units ({lu} and {ru})"
                    )
                return f"({left} {_BINOPS[op]} {right})", lu or ru
            if op is ast.Mult:
                if lu or ru:
                    self.out.unit_ops = True
                return f"({left} * {right})", None
            if op in (ast.Div, ast.Mod):
                if lu or ru:
                    self.out.unit_ops = True
                self.out.divisors.append(right)
                sym = "/" if op is ast.Div else "%"
                return f"({left} {sym} NULLIF({right}, 0))", None
            raise self.fail(node, "Unsupported arithmetic operator (allowed: + - * / %)")
        if isinstance(node, ast.BoolOp):
            parts = [self.visit(v, d)[0] for v in node.values]
            joiner = " AND " if isinstance(node.op, ast.And) else " OR "
            return "(" + joiner.join(parts) + ")", None
        if isinstance(node, ast.Compare):
            terms: list[str] = []
            left, lu = self.visit(node.left, d)
            for cmp, comp in zip(node.ops, node.comparators, strict=True):
                if type(cmp) not in _CMPOPS:
                    raise self.fail(node, "Unsupported comparison (allowed: == != < <= > >=)")
                right, ru = self.visit(comp, d)
                if lu and ru and lu != ru:
                    raise self.fail(
                        node, f"Cannot compare values in different units ({lu} and {ru})"
                    )
                terms.append(f"({left} {_CMPOPS[type(cmp)]} {right})")
                left, lu = right, ru
            return "(" + " AND ".join(terms) + ")", None
        if isinstance(node, ast.IfExp):
            cond, _ = self.visit(node.test, d)
            a, au = self.visit(node.body, d)
            b, bu = self.visit(node.orelse, d)
            return f"(CASE WHEN {cond} THEN {a} ELSE {b} END)", au if au == bu else None
        if isinstance(node, ast.Call):
            return self.call(node, d)
        raise self.fail(node, f"'{type(node).__name__}' is not allowed in expressions")

    def call(self, node: ast.Call, depth: int) -> tuple[str, str | None]:
        if not isinstance(node.func, ast.Name):
            raise self.fail(node, "Only plain function names can be called")
        name = node.func.id
        if node.keywords or any(isinstance(a, ast.Starred) for a in node.args):
            raise self.fail(node, "Keyword or star arguments are not allowed")
        if name == "col":
            if (
                len(node.args) != 1
                or not isinstance(node.args[0], ast.Constant)
                or not isinstance(node.args[0].value, str)
            ):
                raise self.fail(node, 'col() takes one string literal, e.g. col("unit price")')
            return self.column(node.args[0].value, node)
        if name not in FUNCTIONS:
            raise self.fail(
                node, f"Unknown function '{name}'. Allowed: col, {', '.join(sorted(FUNCTIONS))}"
            )
        lo, hi, template = FUNCTIONS[name]
        if not lo <= len(node.args) <= hi:
            raise self.fail(node, f"{name}() takes {lo} to {hi} argument(s)")
        args = [self.visit(a, depth) for a in node.args]
        sqls = [a[0] for a in args]
        unit = args[0][1] if name in ("abs", "round", "floor", "ceil", "coalesce") else None
        if template is not None:
            return template.format(*sqls), unit
        if name == "round":
            if len(node.args) == 2 and not (
                isinstance(node.args[1], ast.Constant) and isinstance(node.args[1].value, int)
            ):
                raise self.fail(node, "round() digits must be an integer literal")
            return f"round({', '.join(sqls)})", unit
        if name == "concat":
            return "concat(" + ", ".join(f"CAST({s} AS VARCHAR)" for s in sqls) + ")", None
        if name == "substr":
            return f"substr({', '.join(sqls)})", None
        return f"coalesce({', '.join(sqls)})", unit  # coalesce


def compile_expression(text: str, schema: DatasetSchema) -> tuple[Compiled, str | None]:
    if len(text) > MAX_EXPRESSION_LENGTH:
        raise NodeError("invalid_expression", "Expression is too long.", field="expression")
    if "\x00" in text:
        raise NodeError("invalid_expression", "Expression contains NUL.", field="expression")
    try:
        tree = ast.parse(text.strip(), mode="eval")
    except SyntaxError as exc:
        raise NodeError(
            "invalid_expression", f"Syntax error: {exc.msg}", field="expression"
        ) from exc
    compiler = _Compiler(schema)
    sql, unit = compiler.visit(tree.body)
    compiler.out.sql = sql
    return compiler.out, unit
