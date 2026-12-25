"""Connector jobs (P8.4): ``connector.check`` (health) and ``connector.load`` (new version).

Both run in the sandboxed job process with network access to the connection's port only.
The connection's secret arrives in ``JobContext.secret`` (decrypted by the runner); it is
never stored in the payload, the result or the logs. Every outcome, success or failure,
updates the connection's health.
"""

from __future__ import annotations

import hashlib
from typing import Any

from pydantic import TypeAdapter

from axiom_api.connectors import load as loader
from axiom_api.connectors import net_policy, rest, sql
from axiom_api.connectors.contracts import (
    ConnectionConfig,
    LoadSpec,
    RestConfig,
    RestSource,
    Source,
    TableSource,
)
from axiom_api.persistence.db import session_scope, utcnow
from axiom_api.persistence.models import Artifact, Connection, Dataset, DatasetSource
from axiom_api.services.catalog import add_artifact
from axiom_api.settings import Settings
from axiom_engine.contracts.ingestion import ColumnSpec, ImportOptions, SourceFormat
from axiom_engine.errors import EngineError
from axiom_engine.ingestion.parquet import import_parquet, inspect_parquet
from axiom_runner.handlers import PARQUET, JobContext, new_dataset, record_version

CONFIG: TypeAdapter[Any] = TypeAdapter(ConnectionConfig)
SOURCE: TypeAdapter[Any] = TypeAdapter(Source)


def _settings(ctx: JobContext) -> Settings:
    if ctx.settings is None:
        raise EngineError("internal_error", "Connector settings were not provided.")
    return ctx.settings


def _health(ctx: JobContext, connection_id: str, status: str, detail: dict[str, Any]) -> None:
    with session_scope(ctx.sessions) as s:
        conn = s.get(Connection, connection_id)
        if conn is not None:
            conn.health_status = status
            conn.health_checked_at = utcnow()
            conn.health_detail = detail


def _sql_access(ctx: JobContext, settings: Settings) -> sql.Access:
    return sql.Access(
        policy=net_policy(settings),
        password=ctx.secret,
        timeout_s=settings.connector_timeout_s,
        ca_file=settings.connector_ca_file,
    )


def _rest_access(ctx: JobContext, settings: Settings) -> rest.RestAccess:
    return rest.RestAccess(
        policy=net_policy(settings),
        token=ctx.secret,
        timeout_s=settings.connector_timeout_s,
        ca_file=settings.connector_ca_file,
        max_response_bytes=min(settings.connector_max_bytes, 256 * 1024 * 1024),
    )


def handle_check(ctx: JobContext) -> dict[str, Any]:
    settings = _settings(ctx)
    connection_id = str(ctx.payload["connection_id"])
    with session_scope(ctx.sessions, write=False) as s:
        conn = s.get(Connection, connection_id)
        if conn is None:
            raise EngineError("connection_missing", "The connection no longer exists.")
        cfg = CONFIG.validate_python(conn.config)
    try:
        if isinstance(cfg, RestConfig):
            client = rest.RestClient(cfg, _rest_access(ctx, settings))
            try:
                status = client.probe(cfg.base_url)
            finally:
                client.close()
            result: dict[str, Any] = {"status": "ok", "http_status": status}
        else:
            with sql.connect(cfg, _sql_access(ctx, settings)) as db:
                tables = sql.list_tables(cfg, db)
            result = {"status": "ok", "tables": tables, "table_count": len(tables)}
    except EngineError as exc:
        _health(ctx, connection_id, "failed", {"code": exc.code, "message": exc.message})
        raise
    _health(ctx, connection_id, "ok", {k: v for k, v in result.items() if k != "tables"})
    return result


def handle_load(ctx: JobContext) -> dict[str, Any]:
    settings = _settings(ctx)
    source_id = str(ctx.payload["dataset_source_id"])
    with session_scope(ctx.sessions, write=False) as s:
        src_row = s.get(DatasetSource, source_id)
        if src_row is None:
            raise EngineError("dataset_source_missing", "The dataset source no longer exists.")
        conn = s.get(Connection, src_row.connection_id)
        if conn is None:
            raise EngineError("connection_missing", "The connection no longer exists.")
        connection_id = conn.id
        cfg = CONFIG.validate_python(conn.config)
        source = SOURCE.validate_python(src_row.source)
        spec = LoadSpec.model_validate(src_row.load)
        watermark = src_row.watermark if spec.mode == "incremental" else None
        previous_locator = previous_digest = None
        if src_row.last_version_id:
            from axiom_api.persistence.models import DatasetVersion  # noqa: PLC0415

            prev = s.get(DatasetVersion, src_row.last_version_id)
            raw = s.get(Artifact, prev.raw_artifact_id) if prev is not None else None
            if raw is not None:
                previous_locator, previous_digest = raw.locator, raw.digest
    try:
        outcome = _extract(
            ctx,
            settings=settings,
            cfg=cfg,
            source=source,
            spec=spec,
            watermark=watermark,
            previous_locator=previous_locator,
        )
    except EngineError as exc:
        _health(ctx, connection_id, "failed", {"code": exc.code, "message": exc.message})
        raise
    digest = "sha256:" + hashlib.sha256(outcome.path.read_bytes()).hexdigest()
    base = {
        "rows": outcome.rows,
        "rows_read": outcome.fresh_rows,
        "drift": outcome.drift,
        "watermark": outcome.watermark,
        "warnings": outcome.warnings,
    }
    if digest == previous_digest:
        with session_scope(ctx.sessions) as s:
            row = s.get(DatasetSource, source_id)
            if row is not None:
                row.last_load_at = utcnow()
        _health(ctx, connection_id, "ok", {"last": "load", "rows_read": outcome.fresh_rows})
        return {"unchanged": True, "dataset_version_id": None, **base}

    inspection = inspect_parquet(outcome.path, ctx.exec_ctx)
    options = ImportOptions(
        format=SourceFormat.PARQUET,
        columns=[
            ColumnSpec(
                source_index=c.index,
                name=c.suggested_name,
                logical_type=c.suggested_type,
                precision=c.precision,
                scale=c.scale,
            )
            for c in inspection.columns
        ],
    )
    imported, parquet_path, rejects_path = import_parquet(
        outcome.path, options, ctx.exec_ctx.temp_dir / "out", ctx.exec_ctx
    )
    ctx.exec_ctx.check_cancelled()
    with session_scope(ctx.sessions) as s:
        row = s.get(DatasetSource, source_id)
        if row is None:
            raise EngineError("dataset_source_missing", "The dataset source no longer exists.")
        raw = add_artifact(
            s,
            ctx.store,
            project_id=ctx.project_id,
            path=outcome.path,
            kind="connector_extract",
            media_type=PARQUET,
            run_id=ctx.run_id,
        )
        dataset = s.get(Dataset, row.dataset_id) if row.dataset_id else None
        if dataset is None:
            dataset = new_dataset(s, ctx.project_id, row.dataset_name)
            row.dataset_id = dataset.id
        version, profile_job_id = record_version(
            s,
            ctx,
            dataset,
            raw_id=raw.id,
            parquet_path=parquet_path,
            rejects_path=rejects_path,
            outcome=imported,
            options=options,
            upload_id=None,
        )
        row.last_version_id = version.id
        row.watermark = outcome.watermark
        row.last_load_at = utcnow()
        result = {
            "unchanged": False,
            "dataset_id": dataset.id,
            "dataset_version_id": version.id,
            "profile_job_id": profile_job_id,
            **base,
        }
    _health(ctx, connection_id, "ok", {"last": "load", "rows_read": outcome.fresh_rows})
    return result


def _extract(
    ctx: JobContext,
    *,
    settings: Settings,
    cfg: Any,
    source: Any,
    spec: LoadSpec,
    watermark: dict[str, Any] | None,
    previous_locator: str | None,
) -> loader.LoadOutcome:
    previous = ctx.store.resolve(previous_locator) if previous_locator else None
    out = ctx.exec_ctx.temp_dir / "extract.parquet"
    with ctx.exec_ctx.connect() as duck:
        if isinstance(cfg, RestConfig):
            fresh, warnings = _rest_extract(
                ctx, settings=settings, cfg=cfg, source=source, watermark=watermark, duck=duck
            )
        else:
            fresh, warnings = _sql_extract(
                ctx,
                settings=settings,
                cfg=cfg,
                source=source,
                spec=spec,
                watermark=watermark,
                duck=duck,
            )
        outcome = loader.finish(duck, spec=spec, previous=previous, out=out, fresh_rows=fresh)
    outcome.warnings = warnings
    return outcome


def _rest_extract(
    ctx: JobContext,
    *,
    settings: Settings,
    cfg: RestConfig,
    source: Any,
    watermark: dict[str, Any] | None,
    duck: Any,
) -> tuple[int, list[dict[str, Any]]]:
    if not isinstance(source, RestSource):
        raise EngineError("source_invalid", "A REST connection needs a REST source.")
    client = rest.RestClient(cfg, _rest_access(ctx, settings))
    try:
        since = str(watermark["value"]) if watermark else None
        records = (rest.flatten(r) for page in rest.pages(client, source, since) for r in page)
        cols, batches, warnings = loader.infer_records(records, settings.connector_max_rows)
    finally:
        client.close()
    fresh = loader.create_fresh(
        duck, cols, batches, max_rows=settings.connector_max_rows, ctx=ctx.exec_ctx
    )
    return fresh, warnings


def _sql_extract(
    ctx: JobContext,
    *,
    settings: Settings,
    cfg: Any,
    source: Any,
    spec: LoadSpec,
    watermark: dict[str, Any] | None,
    duck: Any,
) -> tuple[int, list[dict[str, Any]]]:
    if not isinstance(source, TableSource):
        raise EngineError("source_invalid", "A database connection needs a table source.")
    warnings: list[dict[str, Any]] = []
    with sql.connect(cfg, _sql_access(ctx, settings)) as db:
        found = sql.columns(cfg, db, source.schema_name, source.table)
        by_name = {c.name: c for c in found}
        wanted = source.columns or [c.name for c in found if c.duck_type is not None]
        chosen = []
        for name in wanted:
            col = by_name.get(name)
            if col is None:
                raise EngineError(
                    "connector_column_missing",
                    "A selected column is not in the table.",
                    {"column": name},
                )
            if col.duck_type is None:
                raise EngineError(
                    "connector_type_unsupported",
                    "A selected column has a type Axiom cannot read.",
                    {"column": name, "type": col.source_type},
                )
            chosen.append(col)
        skipped = [c.name for c in found if c.duck_type is None and c.name not in wanted]
        if skipped:
            warnings.append(
                {
                    "code": "columns_skipped",
                    "message": "Columns with unsupported types were not loaded.",
                    "columns": skipped,
                }
            )
        param = loader.watermark_param(watermark) if spec.mode == "incremental" else None
        wm_col = spec.watermark_column if param is not None else None
        stmt = sql.select_statement(cfg, source.schema_name, source.table, chosen, wm_col)
        fresh = loader.create_fresh(
            duck,
            [(c.name, str(c.duck_type)) for c in chosen],
            sql.fetch(db, stmt, (param,) if wm_col else ()),
            max_rows=settings.connector_max_rows,
            ctx=ctx.exec_ctx,
        )
    return fresh, warnings
