"""Exact basic profile of an immutable Parquet snapshot (method ``profile.basic`` v1).

All statistics are computed by DuckDB over the full snapshot (no sampling). See
``docs/methods/profile-basic.md`` for definitions and conventions.
"""

from __future__ import annotations

import datetime as dt
import math
from decimal import Decimal
from pathlib import Path
from typing import Any

import duckdb

from axiom_engine.contracts.envelope import (
    InputRef,
    MethodRef,
    Notice,
    Population,
    Provenance,
    SemanticStatus,
)
from axiom_engine.contracts.profile import (
    PROFILE_METHOD_ID,
    PROFILE_METHOD_VERSION,
    BooleanSummary,
    BoxSummary,
    CategoricalSummary,
    ColumnProfile,
    CorrelationPair,
    CorrelationSummary,
    DatasetProfile,
    Histogram,
    NumericSummary,
    ProfileConfig,
    ProfileEnvelope,
    QuantileValue,
    Scalar,
    TemporalSummary,
    ValueCount,
)
from axiom_engine.contracts.schema import (
    NUMERIC_TYPES,
    TEMPORAL_TYPES,
    ColumnSchema,
    DatasetSchema,
    LogicalType,
    quote_ident,
    quote_literal,
)
from axiom_engine.environment import environment_fingerprint, environment_hash, package_version
from axiom_engine.execution.context import ExecutionContext

QUANTILE_PROBS = (0.05, 0.25, 0.5, 0.75, 0.95)
MAX_SAFE_INT = 2**53 - 1


def json_scalar(value: Any) -> Scalar:
    """Render a DuckDB value as a JSON-safe scalar without precision loss."""
    if value is None or isinstance(value, bool | str):
        return value
    if isinstance(value, int):
        return value if abs(value) <= MAX_SAFE_INT else str(value)
    if isinstance(value, float):
        if math.isnan(value):
            return "NaN"
        if math.isinf(value):
            return "Infinity" if value > 0 else "-Infinity"
        return value
    if isinstance(value, Decimal):
        return str(value)
    if isinstance(value, dt.datetime | dt.date | dt.time):
        return value.isoformat()
    return str(value)


def _f(value: Any) -> float | None:
    return None if value is None else float(value)


class _Profiler:
    def __init__(
        self,
        con: duckdb.DuckDBPyConnection,
        table: str,
        config: ProfileConfig,
        ctx: ExecutionContext,
    ) -> None:
        self.con = con
        self.table = table
        self.config = config
        self.ctx = ctx

    def one(self, sql: str) -> tuple[Any, ...]:
        self.ctx.check_cancelled()
        row = self.con.execute(sql).fetchone()
        if not (row is not None):
            raise RuntimeError("invariant violated: row is not None")
        return row

    def all(self, sql: str) -> list[tuple[Any, ...]]:
        self.ctx.check_cancelled()
        return self.con.execute(sql).fetchall()

    # ------------------------------------------------------------------------------
    def column(self, col: ColumnSchema, row_count: int) -> ColumnProfile:
        q = quote_ident(col.name)
        non_null, distinct = self.one(f"SELECT count({q}), count(DISTINCT {q}) FROM {self.table}")
        null_count = row_count - int(non_null)
        profile = ColumnProfile(
            name=col.name,
            logical_type=col.logical_type,
            unit=col.unit,
            non_null_count=int(non_null),
            null_count=null_count,
            null_rate=(null_count / row_count) if row_count else None,
            distinct_count=int(distinct),
        )
        if not row_count:
            profile.undefined["null_rate"] = "zero rows"
        lt = col.logical_type
        if lt in NUMERIC_TYPES:
            profile.numeric = self.numeric(col)
        if lt in (LogicalType.STRING, LogicalType.INTEGER):
            profile.categorical = self.categorical(col, int(non_null))
        if lt is LogicalType.BOOLEAN:
            t, f = self.one(
                f"SELECT count(*) FILTER (WHERE {q}), count(*) FILTER (WHERE NOT {q}) "
                f"FROM {self.table}"
            )
            profile.boolean = BooleanSummary(true_count=int(t), false_count=int(f))
        if lt in TEMPORAL_TYPES:
            lo, hi = self.one(f"SELECT min({q}), max({q}) FROM {self.table}")
            profile.temporal = TemporalSummary(
                min=None if lo is None else str(json_scalar(lo)),
                max=None if hi is None else str(json_scalar(hi)),
            )
        if (
            lt in (LogicalType.STRING, LogicalType.INTEGER)
            and non_null > 1
            and distinct == non_null
            and null_count == 0
        ):
            profile.warnings.append(
                Notice(
                    code="identifier_like",
                    message="Every value is unique; this column may be an identifier. "
                    "Numeric summaries of identifiers are usually not meaningful.",
                    column=col.name,
                )
            )
        return profile

    def numeric(self, col: ColumnSchema) -> NumericSummary:
        q = quote_ident(col.name)
        is_float = col.logical_type is LogicalType.FLOAT
        # Statistics are computed on DOUBLE: DuckDB's quantile_cont on DECIMAL rounds to
        # the column scale, which would misreport interpolated quantiles.
        x = f"CAST({q} AS DOUBLE)"
        finite = f"{q} IS NOT NULL" + (f" AND isfinite({q})" if is_float else "")
        nan_sql = f"count(*) FILTER (WHERE isnan({q}))" if is_float else "0"
        pinf_sql = f"count(*) FILTER (WHERE {q} = 'inf'::DOUBLE)" if is_float else "0"
        ninf_sql = f"count(*) FILTER (WHERE {q} = '-inf'::DOUBLE)" if is_float else "0"
        probs = ", ".join(str(p) for p in QUANTILE_PROBS)
        row = self.one(
            f"SELECT count(*) FILTER (WHERE {finite}), {nan_sql}, {pinf_sql}, {ninf_sql}, "
            f"count(*) FILTER (WHERE {finite} AND {q} = 0), "
            f"count(*) FILTER (WHERE {finite} AND {q} < 0), "
            f"min({q}) FILTER (WHERE {finite}), max({q}) FILTER (WHERE {finite}), "
            f"avg({x}) FILTER (WHERE {finite}), stddev_samp({x}) FILTER (WHERE {finite}), "
            f"var_samp({x}) FILTER (WHERE {finite}), "
            f"quantile_cont({x}, [{probs}]) FILTER (WHERE {finite}) "
            f"FROM {self.table}"
        )
        n, nan, pinf, ninf, zeros, negs, lo, hi, mean, std, var, quants = row
        n = int(n)
        undefined: dict[str, str] = {}
        if n == 0:
            for key in ("min", "max", "mean", "std", "variance", "quantiles"):
                undefined[key] = "no finite non-null values"
        elif n < 2:
            undefined["std"] = undefined["variance"] = "fewer than 2 finite values"
        quantiles = [
            QuantileValue(p=p, value=None if quants is None else _f(quants[i]))
            for i, p in enumerate(QUANTILE_PROBS)
        ]
        summary = NumericSummary(
            finite_count=n,
            nan_count=int(nan),
            pos_inf_count=int(pinf),
            neg_inf_count=int(ninf),
            zero_count=int(zeros),
            negative_count=int(negs),
            min=json_scalar(lo),
            max=json_scalar(hi),
            mean=_f(mean) if n else None,
            std=_f(std) if n >= 2 else None,
            variance=_f(var) if n >= 2 else None,
            quantiles=quantiles,
            histogram=None,
            box=None,
            undefined=undefined,
        )
        if n:
            summary.histogram = self.histogram(x, finite, float(lo), float(hi), n)
            q1, med, q3 = (quantiles[1].value, quantiles[2].value, quantiles[3].value)
            if not (q1 is not None and med is not None and q3 is not None):
                raise RuntimeError(
                    "invariant violated: q1 is not None and med is not None and q3 is not None"
                )
            summary.box = self.box(x, finite, q1, med, q3)
        return summary

    def histogram(self, x: str, finite: str, lo: float, hi: float, n: int) -> Histogram:
        bins = self.config.histogram_bins
        if hi == lo:
            return Histogram(bin_edges=[lo, hi], counts=[n], n=n)
        width = (hi - lo) / bins
        rows = self.all(
            f"SELECT least(CAST(floor(({x} - {lo!r}) / {width!r}) AS BIGINT), {bins - 1}), "
            f"count(*) FROM {self.table} WHERE {finite} GROUP BY 1 ORDER BY 1"
        )
        counts = [0] * bins
        for b, c in rows:
            counts[max(0, int(b))] += int(c)
        edges = [lo + i * width for i in range(bins)] + [hi]
        return Histogram(bin_edges=edges, counts=counts, n=n)

    def box(self, x: str, finite: str, q1: float, med: float, q3: float) -> BoxSummary:
        iqr = q3 - q1
        lf, uf = q1 - 1.5 * iqr, q3 + 1.5 * iqr
        wl, wh, ol, oh = self.one(
            f"SELECT min({x}) FILTER (WHERE {x} >= {lf!r}), max({x}) FILTER (WHERE {x} <= {uf!r}), "
            f"count(*) FILTER (WHERE {x} < {lf!r}), count(*) FILTER (WHERE {x} > {uf!r}) "
            f"FROM {self.table} WHERE {finite}"
        )
        return BoxSummary(
            q1=q1,
            median=med,
            q3=q3,
            iqr=iqr,
            lower_fence=lf,
            upper_fence=uf,
            whisker_low=float(wl),
            whisker_high=float(wh),
            outlier_low_count=int(ol),
            outlier_high_count=int(oh),
        )

    def categorical(self, col: ColumnSchema, non_null: int) -> CategoricalSummary:
        q = quote_ident(col.name)
        k = self.config.top_k
        rows = self.all(
            f"SELECT {q}, count(*) FROM {self.table} WHERE {q} IS NOT NULL "
            f"GROUP BY 1 ORDER BY 2 DESC, 1 ASC LIMIT {k}"
        )
        top = [ValueCount(value=json_scalar(v), count=int(c)) for v, c in rows]
        summary = CategoricalSummary(
            top_values=top, other_count=non_null - sum(t.count for t in top), top_k=k
        )
        if col.logical_type is LogicalType.STRING:
            empty, ws, mn, mx = self.one(
                f"SELECT count(*) FILTER (WHERE {q} = ''), "
                f"count(*) FILTER (WHERE {q} <> '' AND trim({q}) = ''), "
                f"min(length({q})), max(length({q})) FROM {self.table}"
            )
            summary.empty_string_count = int(empty)
            summary.whitespace_only_count = int(ws)
            summary.min_length = None if mn is None else int(mn)
            summary.max_length = None if mx is None else int(mx)
        return summary

    def correlation(self, columns: list[ColumnSchema]) -> CorrelationSummary | None:
        numeric = [c for c in columns if c.logical_type in NUMERIC_TYPES]
        if len(numeric) < 2:
            return None
        limit = self.config.correlation_max_columns
        used, omitted = numeric[:limit], numeric[limit:]
        parts: list[str] = []
        pairs: list[tuple[str, str]] = []
        for i, a in enumerate(used):
            for b in used[i + 1 :]:
                xa, xb = (
                    f"CAST({quote_ident(a.name)} AS DOUBLE)",
                    f"CAST({quote_ident(b.name)} AS DOUBLE)",
                )
                cond = f"isfinite({xa}) AND isfinite({xb})"
                parts += [
                    f"count(*) FILTER (WHERE {cond})",
                    f"var_samp({xa}) FILTER (WHERE {cond})",
                    f"var_samp({xb}) FILTER (WHERE {cond})",
                    f"corr({xa}, {xb}) FILTER (WHERE {cond})",
                ]
                pairs.append((a.name, b.name))
        row = self.one(f"SELECT {', '.join(parts)} FROM {self.table}")
        out: list[CorrelationPair] = []
        for idx, (a_name, b_name) in enumerate(pairs):
            n, va, vb, r = row[idx * 4 : idx * 4 + 4]
            n = int(n)
            reason: str | None = None
            if n < 3:
                reason = "fewer than 3 complete finite pairs"
            elif not va or not vb:
                reason = "zero variance in at least one column"
            elif r is None or not math.isfinite(float(r)):
                reason = "correlation undefined"
            out.append(
                CorrelationPair(
                    x=a_name,
                    y=b_name,
                    r=None if reason else max(-1.0, min(1.0, float(r))),
                    n_pairs=n,
                    undefined_reason=reason,
                )
            )
        return CorrelationSummary(
            columns=[c.name for c in used], pairs=out, omitted_columns=[c.name for c in omitted]
        )


def profile_parquet(
    path: Path,
    schema: DatasetSchema,
    config: ProfileConfig,
    ctx: ExecutionContext,
    *,
    dataset_version_id: str | None,
    artifact_digest: str,
    run_id: str | None = None,
) -> ProfileEnvelope:
    source = f"read_parquet({quote_literal(str(path))})"
    notices: list[Notice] = []
    with ctx.connect() as con:
        p = _Profiler(con, "snapshot", config, ctx)
        total_rows = int(p.one(f"SELECT count(*) FROM {source}")[0])
        sampled = config.mode == "sample" and total_rows > config.sample_size
        if sampled:
            # DuckDB guarantees REPEATABLE reservoir samples only without multithreading.
            con.execute("SET threads = 1")
            con.execute(
                f"CREATE TEMP TABLE snapshot AS SELECT * FROM {source} "
                f"USING SAMPLE reservoir({config.sample_size} ROWS) REPEATABLE ({config.seed})"
            )
            con.execute(f"SET threads = {ctx.limits.threads}")
        else:
            con.execute(f"CREATE VIEW snapshot AS SELECT * FROM {source}")
            if config.mode == "sample":
                notices.append(
                    Notice(
                        code="sample_not_needed",
                        message=f"The dataset has {total_rows:,} rows (sample size "
                        f"{config.sample_size:,}); all rows were profiled exactly.",
                    )
                )
        row_count = int(p.one("SELECT count(*) FROM snapshot")[0])
        distinct_rows = int(p.one("SELECT count(*) FROM (SELECT DISTINCT * FROM snapshot)")[0])
        columns = [p.column(col, row_count) for col in schema.columns]
        correlation = p.correlation(schema.columns)

    limitations = [
        "Profiles describe this dataset version only; they do not imply causation.",
        "Correlations are Pearson coefficients on pairwise-complete finite values and "
        "capture linear association only.",
        "Numeric statistics exclude nulls, NaN and infinities, which are counted separately.",
    ]
    if sampled:
        limitations.insert(
            0,
            f"Statistics are estimates from a seeded reservoir sample of {row_count:,} of "
            f"{total_rows:,} rows (seed {config.seed}); counts such as nulls, distinct values "
            "and duplicates refer to the sample, not the full dataset.",
        )
    profile = DatasetProfile(
        row_count=total_rows,
        profiled_row_count=row_count,
        column_count=len(schema.columns),
        duplicate_row_count=row_count - distinct_rows,
        columns=columns,
        correlation=correlation,
    )
    warnings = [w for c in columns for w in c.warnings]
    env = environment_fingerprint()
    return ProfileEnvelope(
        method=MethodRef(
            id=PROFILE_METHOD_ID,
            version=PROFILE_METHOD_VERSION,
            library="duckdb",
            library_version=package_version("duckdb"),
        ),
        status=SemanticStatus.SUCCEEDED,
        inputs=[InputRef(dataset_version_id=dataset_version_id, artifact_digest=artifact_digest)],
        parameters={k: v for k, v in config.model_dump().items()},
        population=Population(
            n_total=total_rows,
            n_used=row_count,
            n_excluded=None if sampled else 0,
            exact=not sampled,
            sampling_method="reservoir (DuckDB USING SAMPLE, REPEATABLE, single-threaded)"
            if sampled
            else None,
            sample_seed=config.seed if sampled else None,
        ),
        warnings=[*notices, *warnings],
        assumptions=[],
        limitations=limitations,
        provenance=Provenance(
            environment_hash=environment_hash(env), environment=env, run_id=run_id
        ),
        result=profile,
    )
