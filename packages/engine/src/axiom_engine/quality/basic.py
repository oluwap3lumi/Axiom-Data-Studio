"""Data-quality checks on an immutable snapshot (method ``quality.basic`` v1).

Every rule reports its denominator, exclusions, failures, failure rate, threshold and
capped row-level evidence (1-based snapshot row numbers). Import-time type conformance is
reported from the version's recorded rejections; it is not re-derived.
"""

from __future__ import annotations

import datetime as dt
from pathlib import Path
from typing import Any

import duckdb

from axiom_engine.contracts.envelope import (
    InputRef,
    MethodRef,
    Population,
    Provenance,
    SemanticStatus,
)
from axiom_engine.contracts.quality import (
    IMPORT_RULE_ID,
    QUALITY_METHOD_ID,
    QUALITY_METHOD_VERSION,
    EvidenceRow,
    QualityConfig,
    QualityEnvelope,
    QualityReport,
    QualityRule,
    RuleKind,
    RuleResult,
    RuleStatus,
)
from axiom_engine.contracts.schema import (
    NUMERIC_TYPES,
    TEMPORAL_TYPES,
    ColumnSchema,
    DatasetSchema,
    LogicalType,
    duckdb_type,
    quote_ident,
    quote_literal,
)
from axiom_engine.environment import environment_fingerprint, environment_hash, package_version
from axiom_engine.errors import EngineError
from axiom_engine.execution.context import ExecutionContext
from axiom_engine.profiling.basic import json_scalar

ROW = "__axiom_row"  # 1-based snapshot row number (never collides: reserved prefix)


def validate_rules(schema: DatasetSchema, config: QualityConfig) -> None:
    """Reject rules that reference unknown columns or incompatible types."""
    cols = {c.name: c for c in schema.columns}
    for rule in config.rules:
        for name in rule.columns:
            if name not in cols:
                raise EngineError(
                    "invalid_rule",
                    f"Rule '{rule.id}' references an unknown column.",
                    {"rule_id": rule.id, "column": name},
                )
        col = cols[rule.columns[0]]
        if rule.kind is RuleKind.RANGE:
            if col.logical_type not in NUMERIC_TYPES | TEMPORAL_TYPES:
                raise EngineError(
                    "invalid_rule",
                    f"Range rule '{rule.id}' needs a numeric or temporal column.",
                    {"rule_id": rule.id},
                )
            for bound in (rule.min, rule.max):
                _bound_literal(col, bound, rule.id)
        if rule.kind is RuleKind.ALLOWED_VALUES and col.logical_type in (
            LogicalType.FLOAT,
            LogicalType.DECIMAL,
            *TEMPORAL_TYPES,
        ):
            raise EngineError(
                "invalid_rule",
                f"Allowed-values rule '{rule.id}' applies to text, integer or boolean columns.",
                {"rule_id": rule.id},
            )


def _bound_literal(col: ColumnSchema, bound: float | str | None, rule_id: str) -> str | None:
    if bound is None:
        return None
    if col.logical_type in NUMERIC_TYPES:
        try:
            value = float(bound)
        except (TypeError, ValueError) as exc:
            raise EngineError(
                "invalid_rule",
                f"Range rule '{rule_id}' has a non-numeric bound.",
                {"rule_id": rule_id},
            ) from exc
        return repr(value)
    text = str(bound)
    try:
        if col.logical_type is LogicalType.DATE:
            dt.date.fromisoformat(text)
        else:
            dt.datetime.fromisoformat(text)
    except ValueError as exc:
        raise EngineError(
            "invalid_rule",
            f"Range rule '{rule_id}' needs ISO-8601 date/time bounds.",
            {"rule_id": rule_id},
        ) from exc
    return f"CAST({quote_literal(text)} AS {duckdb_type(col)})"


def _rate(failed: int, evaluated: int) -> float | None:
    return failed / evaluated if evaluated else None


def _status(rate: float | None, threshold: float) -> RuleStatus:
    if rate is None:
        return RuleStatus.NOT_EVALUATED
    return RuleStatus.PASSED if rate <= threshold else RuleStatus.FAILED


class _Checker:
    def __init__(
        self,
        con: duckdb.DuckDBPyConnection,
        schema: DatasetSchema,
        limit: int,
        ctx: ExecutionContext,
    ) -> None:
        self.con = con
        self.cols = {c.name: c for c in schema.columns}
        self.limit = limit
        self.ctx = ctx

    def scalar(self, sql: str) -> Any:
        self.ctx.check_cancelled()
        row = self.con.execute(sql).fetchone()
        return None if row is None else row[0]

    def evidence(self, where: str, columns: list[str], order: str = ROW) -> list[EvidenceRow]:
        self.ctx.check_cancelled()
        sel = ", ".join(quote_ident(c) for c in columns)
        rows = self.con.execute(
            f"SELECT {ROW}, {sel} FROM snap WHERE {where} ORDER BY {order} LIMIT {self.limit}"
        ).fetchall()
        return [
            EvidenceRow(
                row_number=int(r[0]),
                values={c: json_scalar(v) for c, v in zip(columns, r[1:], strict=True)},
            )
            for r in rows
        ]

    def run(self, rule: QualityRule, row_count: int) -> RuleResult:
        name = rule.columns[0]
        q = quote_ident(name)
        col = self.cols[name]
        base: dict[str, Any] = {
            "rule_id": rule.id,
            "kind": rule.kind.value,
            "columns": rule.columns,
            "max_failure_rate": rule.max_failure_rate,
        }
        if rule.kind is RuleKind.NOT_NULL:
            failed = int(self.scalar(f"SELECT count(*) FROM snap WHERE {q} IS NULL"))
            return self._result(
                base,
                description=f"{name} is never null",
                evaluated=row_count,
                excluded=0,
                failed=failed,
                evidence=self.evidence(f"{q} IS NULL", [name]) if failed else [],
                note=None,
                details={},
            )
        if rule.kind is RuleKind.UNIQUE:
            keys = ", ".join(quote_ident(c) for c in rule.columns)
            nonnull = " AND ".join(f"{quote_ident(c)} IS NOT NULL" for c in rule.columns)
            evaluated = int(self.scalar(f"SELECT count(*) FROM snap WHERE {nonnull}"))
            groups_sql = (
                f"SELECT {keys} FROM snap WHERE {nonnull} GROUP BY {keys} HAVING count(*) > 1"
            )
            dup_groups = int(self.scalar(f"SELECT count(*) FROM ({groups_sql})"))
            in_dup = (
                f"({keys}) IN ({groups_sql})"
                if len(rule.columns) > 1
                else f"{keys} IN ({groups_sql})"
            )
            failed = int(self.scalar(f"SELECT count(*) FROM snap WHERE {nonnull} AND {in_dup}"))
            return self._result(
                base,
                description=f"({', '.join(rule.columns)}) is unique among rows with no null key",
                evaluated=evaluated,
                excluded=row_count - evaluated,
                failed=failed,
                evidence=self.evidence(f"{nonnull} AND {in_dup}", rule.columns, f"{keys}, {ROW}")
                if failed
                else [],
                note="Rows with a null in any key column are excluded. Failures count every row "
                "in a duplicated key group.",
                details={"duplicate_key_groups": dup_groups, "excess_rows": failed - dup_groups},
            )
        if rule.kind is RuleKind.RANGE:
            lo = _bound_literal(col, rule.min, rule.id)
            hi = _bound_literal(col, rule.max, rule.id)
            lt, gt = ("<", ">") if rule.inclusive else ("<=", ">=")
            parts = [f"{q} {lt} {lo}" if lo else None, f"{q} {gt} {hi}" if hi else None]
            violation = " OR ".join(p for p in parts if p)
            evaluable = f"{q} IS NOT NULL"
            note = "Null values are excluded."
            if col.logical_type is LogicalType.FLOAT:
                evaluable += f" AND NOT isnan({q})"
                note = "Null and NaN values are excluded; infinities are evaluated."
            evaluated = int(self.scalar(f"SELECT count(*) FROM snap WHERE {evaluable}"))
            where = f"{evaluable} AND ({violation})"
            failed = int(self.scalar(f"SELECT count(*) FROM snap WHERE {where}"))
            bracket = ("[", "]") if rule.inclusive else ("(", ")")
            desc = (
                f"{name} in {bracket[0]}{rule.min if rule.min is not None else '-∞'}, "
                f"{rule.max if rule.max is not None else '+∞'}{bracket[1]}"
            )
            if col.unit:
                desc += f" {col.unit}"
            return self._result(
                base,
                description=desc,
                evaluated=evaluated,
                excluded=row_count - evaluated,
                failed=failed,
                evidence=self.evidence(where, [name]) if failed else [],
                note=note,
                details={},
            )
        # allowed values: compare canonical text forms
        allowed = rule.allowed or []
        values = ", ".join(quote_literal(v) for v in allowed)
        text = (
            f"CAST({q} AS VARCHAR)"
            if col.logical_type is not LogicalType.BOOLEAN
            else (f"CASE WHEN {q} THEN 'true' ELSE 'false' END")
        )
        evaluated = int(self.scalar(f"SELECT count(*) FROM snap WHERE {q} IS NOT NULL"))
        where = f"{q} IS NOT NULL AND {text} NOT IN ({values})"
        failed = int(self.scalar(f"SELECT count(*) FROM snap WHERE {where}"))
        shown = ", ".join(allowed[:5]) + (" …" if len(allowed) > 5 else "")
        return self._result(
            base,
            description=f"{name} in {{{shown}}}",
            evaluated=evaluated,
            excluded=row_count - evaluated,
            failed=failed,
            evidence=self.evidence(where, [name]) if failed else [],
            note="Null values are excluded. Comparison is exact and case-sensitive.",
            details={},
        )

    def _result(
        self,
        base: dict[str, Any],
        *,
        description: str,
        evaluated: int,
        excluded: int,
        failed: int,
        evidence: list[EvidenceRow],
        note: str | None,
        details: dict[str, int],
    ) -> RuleResult:
        rate = _rate(failed, evaluated)
        return RuleResult(
            **base,
            description=description,
            status=_status(rate, base["max_failure_rate"]),
            n_evaluated=evaluated,
            n_excluded=excluded,
            n_failed=failed,
            failure_rate=rate,
            undefined_reason=None if rate is not None else "no evaluable rows",
            note=note,
            details=details,
            evidence=evidence,
            evidence_truncated=failed > len(evidence),
        )


def check_quality(
    path: Path,
    schema: DatasetSchema,
    config: QualityConfig,
    ctx: ExecutionContext,
    *,
    rejected_line_count: int,
    include_import_rule: bool = True,
    dataset_version_id: str | None,
    artifact_digest: str,
    run_id: str | None = None,
) -> QualityEnvelope:
    validate_rules(schema, config)
    with ctx.connect() as con:
        con.execute(
            f"CREATE VIEW snap AS SELECT * EXCLUDE (file_row_number), file_row_number + 1 AS {ROW} "
            f"FROM read_parquet({quote_literal(str(path))}, file_row_number=true)"
        )
        checker = _Checker(con, schema, config.evidence_limit, ctx)
        row_count = int(checker.scalar("SELECT count(*) FROM snap"))
        source_records = row_count + rejected_line_count
        import_rate = _rate(rejected_line_count, source_records)
        results = (
            []
            if not include_import_rule
            else [
                RuleResult(
                    rule_id=IMPORT_RULE_ID,
                    kind="type_conformance",
                    columns=[],
                    description="Source records conform to the confirmed schema at import",
                    status=_status(import_rate, 0.0),
                    n_evaluated=source_records,
                    n_failed=rejected_line_count,
                    failure_rate=import_rate,
                    max_failure_rate=0.0,
                    undefined_reason=None if import_rate is not None else "no source records",
                    note="From the import's recorded rejections; see the version's rejected-record "
                    "evidence. Rejected records are not part of the snapshot.",
                )
            ]
        )
        results += [checker.run(rule, row_count) for rule in config.rules]
    report = QualityReport(
        row_count=row_count,
        results=results,
        passed=sum(r.status is RuleStatus.PASSED for r in results),
        failed=sum(r.status is RuleStatus.FAILED for r in results),
        not_evaluated=sum(r.status is RuleStatus.NOT_EVALUATED for r in results),
    )
    env = environment_fingerprint()
    return QualityEnvelope(
        method=MethodRef(
            id=QUALITY_METHOD_ID,
            version=QUALITY_METHOD_VERSION,
            library="duckdb",
            library_version=package_version("duckdb"),
        ),
        status=SemanticStatus.SUCCEEDED,
        inputs=[InputRef(dataset_version_id=dataset_version_id, artifact_digest=artifact_digest)],
        parameters=config.model_dump(mode="json"),
        population=Population(n_total=row_count, n_used=row_count, n_excluded=0, exact=True),
        limitations=[
            "Checks report rule violations in this version only; they do not explain causes.",
            "Evidence is capped; counts are exact.",
        ],
        provenance=Provenance(
            environment_hash=environment_hash(env), environment=env, run_id=run_id
        ),
        result=report,
    )
