"""Shared infrastructure for statistical methods.

* ``require_stats`` gives a clear install message if the ``stats`` extra is missing.
* ``load_frame`` reads only the requested columns of an immutable snapshot through DuckDB,
  keeping row order, and refuses (rather than silently sampling) beyond ``MAX_ROWS``.
* ``StatMethod`` is the registry base class: declarative metadata (MethodInfo) + a
  validated Pydantic config + ``validate`` (schema-level) + ``compute``.
* ``run_method`` wraps a computation into a :class:`StatEnvelope` with input digests,
  parameters, library versions, environment and timing.
"""

from __future__ import annotations

import math
import time
from abc import ABC, abstractmethod
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, ClassVar

from pydantic import BaseModel, ConfigDict, ValidationError

from axiom_engine.contracts.envelope import (
    InputRef,
    MethodRef,
    Notice,
    Population,
    Provenance,
    SemanticStatus,
)
from axiom_engine.contracts.schema import (
    NUMERIC_TYPES,
    ColumnSchema,
    DatasetSchema,
    LogicalType,
    quote_ident,
    quote_literal,
)
from axiom_engine.contracts.stats import (
    DEFAULT_SCALE,
    Assumption,
    MeasurementScale,
    MethodFamily,
    MethodInfo,
    Reference,
    StatEnvelope,
    StatisticalResult,
    VariableRole,
)
from axiom_engine.environment import environment_fingerprint, environment_hash, package_version
from axiom_engine.errors import EngineError
from axiom_engine.execution.context import ExecutionContext

MAX_ROWS = 20_000_000  # in-memory statistics bound; larger inputs are refused, not sampled


class StrictConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")


def require_stats() -> None:
    try:
        import numpy  # noqa: F401, PLC0415 - availability probe
        import scipy  # noqa: F401, PLC0415
    except ImportError as exc:  # pragma: no cover - exercised only without the extra
        raise EngineError(
            "stats_extra_missing",
            "Statistical methods need the 'stats' extra: install axiom-engine[stats].",
        ) from exc


@dataclass
class Column:
    """One loaded column. ``values`` is float64 for numeric columns (NaN where null or
    non-finite, see masks) or an object array otherwise."""

    name: str
    schema: ColumnSchema
    values: Any  # numpy.ndarray
    null: Any  # bool ndarray: SQL NULL
    nonfinite: Any  # bool ndarray: NaN/±inf (float columns only)

    @property
    def valid(self) -> Any:
        return ~(self.null | self.nonfinite)


@dataclass
class Frame:
    n_rows: int
    columns: dict[str, Column]

    def __getitem__(self, name: str) -> Column:
        return self.columns[name]


def column_schema(schema: DatasetSchema, name: str) -> ColumnSchema:
    for c in schema.columns:
        if c.name == name:
            return c
    raise EngineError("unknown_column", f"Column '{name}' does not exist.", {"column": name})


def require_numeric(schema: DatasetSchema, name: str) -> ColumnSchema:
    col = column_schema(schema, name)
    if col.logical_type not in NUMERIC_TYPES:
        raise EngineError(
            "invalid_variable",
            f"'{name}' is {col.logical_type.value}; this analysis needs a numeric variable.",
            {"column": name},
        )
    return col


def scale_of(col: ColumnSchema, declared: MeasurementScale | None = None) -> MeasurementScale:
    return declared or DEFAULT_SCALE[col.logical_type]


def load_frame(
    path: Path,
    schema: DatasetSchema,
    names: Sequence[str],
    ctx: ExecutionContext,
    *,
    native: Sequence[str] = (),
) -> Frame:
    """Load the named columns (deduplicated, row order preserved).

    Numeric columns in ``names`` become float64; columns in ``native`` keep their Python
    values in an object array (exact integers, dates, strings) — used for grouping keys.
    """
    require_stats()
    import numpy as np  # noqa: PLC0415 - optional dependency

    native_set = set(native)
    wanted = list(dict.fromkeys([*names, *native]))
    cols = {n: column_schema(schema, n) for n in wanted}
    lit = quote_literal(str(path))
    with ctx.connect() as con:
        row = con.execute(f"SELECT count(*) FROM read_parquet({lit})").fetchone()
        n_rows = int(row[0]) if row else 0
        if n_rows > MAX_ROWS:
            raise EngineError(
                "too_many_rows",
                f"The input has {n_rows:,} rows; in-memory statistics are limited to "
                f"{MAX_ROWS:,}. Filter or aggregate the data first (no silent sampling).",
            )
        out: dict[str, Column] = {}
        for name, col in cols.items():
            ctx.check_cancelled()
            q = quote_ident(name)
            numeric = col.logical_type in NUMERIC_TYPES and name not in native_set
            sql = (
                f"SELECT {f'CAST({q} AS DOUBLE)' if numeric else q} AS v "
                f"FROM read_parquet({lit}, file_row_number=true) ORDER BY file_row_number"
            )
            if numeric:
                arr = con.execute(sql).fetchnumpy()["v"]
                # Masked array when NULLs exist (mask = NULL, data = placeholder).
                null = np.ma.getmaskarray(arr).copy()
                data = np.ma.getdata(arr)
            else:
                # Native Python values (exact ints/decimals/dates); bounded by MAX_ROWS.
                raw = [r[0] for r in con.execute(sql).fetchall()]
                data = np.empty(len(raw), dtype=object)
                data[:] = raw
                null = np.fromiter((v is None for v in raw), dtype=bool, count=len(raw))
            if numeric:
                values = np.asarray(data, dtype=np.float64).copy()
                values[null] = np.nan
                nonfinite = ~null & ~np.isfinite(values)
                values[nonfinite] = np.nan
            else:
                values = data
                nonfinite = np.zeros(len(values), dtype=bool)
                if col.logical_type is LogicalType.FLOAT:  # NaN/inf grouping keys
                    nonfinite = np.fromiter(
                        (v is not None and not math.isfinite(v) for v in values),
                        dtype=bool,
                        count=len(values),
                    )
            out[name] = Column(name, col, values, null, nonfinite)
    return Frame(n_rows=n_rows, columns=out)


def finite_or_none(value: Any) -> float | None:
    """Convert to float; NaN/inf become None (callers attach the undefined reason)."""
    import math  # noqa: PLC0415

    if value is None:
        return None
    f = float(value)
    return f if math.isfinite(f) else None


def as_json_scalar(value: Any) -> Any:
    import datetime as dt  # noqa: PLC0415
    import math  # noqa: PLC0415
    from decimal import Decimal  # noqa: PLC0415

    if value is None or isinstance(value, bool | str):
        return value
    if isinstance(value, int):
        return value if abs(value) <= 2**53 - 1 else str(value)
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    if isinstance(value, Decimal):
        return str(value)
    if isinstance(value, dt.date | dt.datetime):
        return value.isoformat()
    try:
        f = float(value)  # numpy scalars
    except (TypeError, ValueError):
        return str(value)
    if f.is_integer() and "int" in type(value).__name__:
        return int(f)
    return f if math.isfinite(f) else None


class StatMethod(ABC):
    """Base class for registered statistical methods."""

    id: ClassVar[str]
    version: ClassVar[int] = 1
    family: ClassVar[MethodFamily]
    title: ClassVar[str]
    purpose: ClassVar[str]
    roles: ClassVar[tuple[VariableRole, ...]]
    config_model: ClassVar[type[BaseModel]]
    assumptions: ClassVar[tuple[Assumption, ...]] = ()
    sample_requirements: ClassVar[str]
    missing_policy: ClassVar[str]
    computation: ClassVar[str]
    outputs: ClassVar[tuple[str, ...]]
    interpretation_rules: ClassVar[tuple[str, ...]] = ()
    limitations: ClassVar[tuple[str, ...]] = ()
    references: ClassVar[tuple[Reference, ...]] = ()
    library: ClassVar[str] = "numpy/scipy"

    @property
    def node_type(self) -> str:
        return f"analysis.{self.id}"

    def parse(self, raw: dict[str, Any]) -> Any:
        try:
            return self.config_model.model_validate(raw)
        except ValidationError as exc:
            first = exc.errors()[0]
            loc = ".".join(str(p) for p in first.get("loc", ()))
            raise EngineError(
                "invalid_config", f"Invalid configuration: {first.get('msg')}", {"field": loc}
            ) from exc

    @abstractmethod
    def validate(self, schema: DatasetSchema, config: Any) -> list[Notice]:
        """Schema-level checks (columns exist, scales/types fit). Raise EngineError if not."""

    @abstractmethod
    def execute(
        self, path: Path, schema: DatasetSchema, config: Any, ctx: ExecutionContext
    ) -> StatisticalResult:
        """Compute the result from an immutable Parquet snapshot."""

    def info(self) -> MethodInfo:
        return MethodInfo(
            id=self.id,
            version=self.version,
            family=self.family,
            title=self.title,
            purpose=self.purpose,
            roles=list(self.roles),
            parameters_schema=self.config_model.model_json_schema(),
            assumptions=list(self.assumptions),
            sample_requirements=self.sample_requirements,
            missing_policy=self.missing_policy,
            computation=self.computation,
            outputs=list(self.outputs),
            interpretation_rules=list(self.interpretation_rules),
            limitations=list(self.limitations),
            references=list(self.references),
            library=self.library,
            workflow_node_type=self.node_type,
        )


class FrameMethod(StatMethod):
    """A method computed in memory over loaded columns (numeric arithmetic)."""

    @abstractmethod
    def columns(self, config: Any) -> list[str]:
        """Columns to load (numeric columns are cast to float64)."""

    def native_columns(self, config: Any) -> list[str]:
        """Columns loaded with their native Python values (e.g. grouping keys)."""
        return []

    @abstractmethod
    def compute(self, frame: Frame, config: Any, ctx: ExecutionContext) -> StatisticalResult: ...

    def execute(
        self, path: Path, schema: DatasetSchema, config: Any, ctx: ExecutionContext
    ) -> StatisticalResult:
        frame = load_frame(
            path, schema, self.columns(config), ctx, native=self.native_columns(config)
        )
        return self.compute(frame, config, ctx)


def library_versions() -> dict[str, str]:
    return {p: package_version(p) for p in ("numpy", "scipy", "statsmodels", "duckdb")}


def run_method(
    method: StatMethod,
    path: Path,
    schema: DatasetSchema,
    raw_config: dict[str, Any],
    ctx: ExecutionContext,
    *,
    dataset_version_id: str | None,
    artifact_digest: str,
    run_id: str | None = None,
) -> StatEnvelope:
    """Validate, load, compute and wrap a method result (shared by API, workflow and CLI)."""
    config = method.parse(raw_config)
    warnings = method.validate(schema, config)
    started = time.perf_counter()
    result = method.execute(path, schema, config, ctx)
    result.duration_ms = int((time.perf_counter() - started) * 1000)
    env = environment_fingerprint() | {f"lib:{k}": v for k, v in library_versions().items()}
    status = SemanticStatus.SUCCEEDED
    if any(c.finding in {"evidence_against", "violated"} for c in result.assumption_checks):
        status = SemanticStatus.ASSUMPTION_WARNING
    if result.semantic_status is not None and result.semantic_status != SemanticStatus.SUCCEEDED:
        status = result.semantic_status  # e.g. not_identified: no estimate was produced
    seed = raw_config.get("seed")
    return StatEnvelope(
        method=MethodRef(
            id=method.id,
            version=method.version,
            library=method.library,
            library_version=", ".join(f"{k} {v}" for k, v in library_versions().items()),
        ),
        status=status,
        inputs=[InputRef(dataset_version_id=dataset_version_id, artifact_digest=artifact_digest)],
        parameters=config.model_dump(mode="json"),
        population=Population(
            n_total=result.sample.n_rows,
            n_used=result.sample.n_used,
            n_excluded=result.sample.n_rows - result.sample.n_used,
            exact=True,
            sample_seed=int(seed) if isinstance(seed, int) else None,
        ),
        warnings=warnings,
        assumptions=[a.statement for a in method.assumptions],
        limitations=list(method.limitations),
        provenance=Provenance(
            seed=int(seed) if isinstance(seed, int) else None,
            environment_hash=environment_hash(env),
            environment=env,
            run_id=run_id,
        ),
        result=result,
    )


__all__ = [
    "MAX_ROWS",
    "Column",
    "Frame",
    "FrameMethod",
    "LogicalType",
    "StatMethod",
    "StrictConfig",
    "load_frame",
    "require_numeric",
    "run_method",
]
