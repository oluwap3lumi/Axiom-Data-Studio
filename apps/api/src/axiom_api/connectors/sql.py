"""Read-only PostgreSQL and SQL Server sources (P8.4).

* Connections go through ``netguard`` (checked address, pinned socket) and use TLS with
  certificate and host name verification unless the database is on this computer and TLS
  was turned off.
* Read-only: PostgreSQL sessions are set to ``default_transaction_read_only``; SQL Server
  has no read-only session, so connect with a login that can only read (``db_datareader``).
  Axiom itself only ever sends the statements in this module: catalog queries and one
  ``SELECT`` per load, built from names that were first found in the catalog and then
  quoted. Watermarks are bound as parameters. No user SQL is executed.
* Every statement has a timeout; rows are streamed in batches into the job's DuckDB.
"""

from __future__ import annotations

import contextlib
import datetime as dt
import ssl
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from decimal import Decimal
from typing import Any

from axiom_api.connectors.contracts import PostgresConfig, SqlServerConfig
from axiom_api.connectors.netguard import NetPolicy
from axiom_engine.errors import EngineError

BATCH = 5000
MAX_TABLES = 1000


@dataclass(frozen=True)
class SourceColumn:
    name: str
    source_type: str
    duck_type: str | None  # None: not supported (binary, arrays, user-defined types)
    select_as_text: bool = False


@dataclass(frozen=True)
class Access:
    policy: NetPolicy
    password: str | None
    timeout_s: int
    ca_file: str | None


def _err(code: str, message: str, **details: Any) -> EngineError:
    return EngineError(code, message, {k: v for k, v in details.items() if v is not None})


# --- PostgreSQL ---------------------------------------------------------------------------
def _pg_type(data_type: str, precision: int | None, scale: int | None) -> tuple[str | None, bool]:
    t = data_type.lower()
    if t in ("smallint", "integer", "bigint"):
        return "BIGINT", False
    if t in ("real", "double precision"):
        return "DOUBLE", False
    if t == "numeric":
        if precision and precision <= 38:
            return f"DECIMAL({precision},{scale or 0})", False
        return "VARCHAR", True  # unbounded numeric: kept exact as text
    if t == "boolean":
        return "BOOLEAN", False
    if t == "date":
        return "DATE", False
    if t == "timestamp without time zone":
        return "TIMESTAMP", False
    if t == "timestamp with time zone":
        return "TIMESTAMPTZ", False
    if t in ("text", "character varying", "character", "citext", "name"):
        return "VARCHAR", False
    if t in ("bytea", "array", "user-defined"):
        return None, False
    return "VARCHAR", True  # uuid, json, jsonb, time, interval, inet, money, ...


def _pg_error(exc: BaseException) -> EngineError:
    import pg8000.exceptions as pe  # noqa: PLC0415

    if isinstance(exc, ssl.SSLError):
        return _err("connector_tls_failed", "The TLS connection to the database failed.")
    if isinstance(exc, pe.DatabaseError) and exc.args and isinstance(exc.args[0], dict):
        state = str(exc.args[0].get("C", ""))
        mapping = {
            "28P01": ("connector_auth_failed", "The database refused the user name or password."),
            "28000": ("connector_auth_failed", "The database refused the sign-in."),
            "3D000": ("connector_not_found", "The database does not exist."),
            "42P01": ("connector_not_found", "The table does not exist."),
            "42501": ("connector_permission_denied", "The database user may not read this."),
            "57014": ("connector_timeout", "The query took longer than the time limit."),
        }
        code, msg = mapping.get(
            state, ("connector_query_failed", "The database refused the query.")
        )
        return _err(code, msg, sqlstate=state or None)
    if isinstance(exc, pe.InterfaceError | OSError | TimeoutError):
        return _err(
            "connector_unreachable", "The database could not be reached.", reason=type(exc).__name__
        )
    return _err(
        "connector_query_failed", "The database returned an error.", reason=type(exc).__name__
    )


def _tls_context(ca_file: str | None) -> ssl.SSLContext:
    ctx = ssl.create_default_context(cafile=ca_file)
    ctx.minimum_version = ssl.TLSVersion.TLSv1_2
    return ctx


@contextmanager
def _postgres(cfg: PostgresConfig, access: Access) -> Iterator[Any]:
    import pg8000.dbapi  # noqa: PLC0415

    sock = access.policy.connect(cfg.host, cfg.port, access.timeout_s)
    try:
        conn = pg8000.dbapi.connect(
            user=cfg.user,
            password=access.password,
            host=cfg.host,  # TLS server name; the socket is already connected
            port=cfg.port,
            database=cfg.database,
            ssl_context=_tls_context(access.ca_file) if cfg.tls == "verify" else None,
            sock=sock,
            timeout=access.timeout_s,
            application_name="axiom-connector",
        )
    except Exception as exc:
        sock.close()
        raise _pg_error(exc) from exc
    try:
        conn.autocommit = True
        cur = conn.cursor()
        cur.execute("SET default_transaction_read_only = on")
        cur.execute(f"SET statement_timeout = {int(access.timeout_s) * 1000}")
        yield conn
    except EngineError:
        raise
    except Exception as exc:
        raise _pg_error(exc) from exc
    finally:
        with contextlib.suppress(Exception):  # closing a broken connection
            conn.close()


# --- SQL Server -----------------------------------------------------------------------------
_MS_INT = {"tinyint", "smallint", "int", "bigint"}
_MS_TEXT = {"char", "varchar", "nchar", "nvarchar", "text", "ntext"}


def _ms_type(data_type: str, precision: int | None, scale: int | None) -> tuple[str | None, bool]:
    t = data_type.lower()
    if t in _MS_INT:
        return "BIGINT", False
    if t == "bit":
        return "BOOLEAN", False
    if t in ("real", "float"):
        return "DOUBLE", False
    if t in ("decimal", "numeric"):
        return f"DECIMAL({precision or 18},{scale or 0})", False
    if t == "money":
        return "DECIMAL(19,4)", False
    if t == "smallmoney":
        return "DECIMAL(10,4)", False
    if t == "date":
        return "DATE", False
    if t in ("datetime", "datetime2", "smalldatetime"):
        return "TIMESTAMP", False
    if t == "datetimeoffset":
        return "TIMESTAMPTZ", False
    if t in _MS_TEXT:
        return "VARCHAR", False
    if t in ("uniqueidentifier", "xml", "time"):
        return "VARCHAR", True
    return None, False  # binary, varbinary, image, sql_variant, geography, hierarchyid, ...


def _ms_error(exc: BaseException) -> EngineError:
    import pytds  # noqa: PLC0415

    if isinstance(exc, pytds.LoginError):
        return _err("connector_auth_failed", "The database refused the user name or password.")
    number = getattr(exc, "number", None)
    if isinstance(exc, pytds.Error) and number is not None:
        mapping = {
            208: ("connector_not_found", "The table does not exist."),
            229: ("connector_permission_denied", "The database user may not read this."),
            4060: ("connector_not_found", "The database does not exist or may not be opened."),
            18456: ("connector_auth_failed", "The database refused the user name or password."),
        }
        code, msg = mapping.get(
            int(number), ("connector_query_failed", "The database refused the query.")
        )
        return _err(code, msg, error_number=int(number))
    if isinstance(exc, pytds.TimeoutError | TimeoutError):
        return _err("connector_timeout", "The query took longer than the time limit.")
    if type(exc).__module__.startswith("OpenSSL") or isinstance(exc, ssl.SSLError):
        return _err("connector_tls_failed", "The TLS connection to the database failed.")
    if isinstance(exc, OSError | pytds.OperationalError | pytds.InterfaceError):
        return _err(
            "connector_unreachable", "The database could not be reached.", reason=type(exc).__name__
        )
    return _err(
        "connector_query_failed", "The database returned an error.", reason=type(exc).__name__
    )


@contextmanager
def _sqlserver(cfg: SqlServerConfig, access: Access) -> Iterator[Any]:
    import certifi  # noqa: PLC0415
    import pytds  # noqa: PLC0415

    sock = access.policy.connect(cfg.host, cfg.port, access.timeout_s)
    try:
        conn = pytds.connect(
            dsn=cfg.host,  # TLS host name check; the socket is already connected
            port=cfg.port,
            database=cfg.database,
            user=cfg.user,
            password=access.password,
            sock=sock,
            cafile=(access.ca_file or certifi.where()) if cfg.tls == "verify" else None,
            validate_host=True,
            readonly=True,
            autocommit=True,
            timeout=access.timeout_s,
            login_timeout=access.timeout_s,
            appname="axiom-connector",
            disable_connect_retry=True,
        )
    except Exception as exc:
        sock.close()
        raise _ms_error(exc) from exc
    try:
        yield conn
    except EngineError:
        raise
    except Exception as exc:
        raise _ms_error(exc) from exc
    finally:
        with contextlib.suppress(Exception):  # closing a broken connection
            conn.close()


# --- shared ---------------------------------------------------------------------------------
Config = PostgresConfig | SqlServerConfig


@contextmanager
def connect(cfg: Config, access: Access) -> Iterator[Any]:
    if isinstance(cfg, PostgresConfig):
        with _postgres(cfg, access) as conn:
            yield conn
    else:
        with _sqlserver(cfg, access) as conn:
            yield conn


def quote(cfg: Config, name: str) -> str:
    if isinstance(cfg, PostgresConfig):
        return '"' + name.replace('"', '""') + '"'
    return "[" + name.replace("]", "]]") + "]"


_SYSTEM = {
    "postgresql": "('pg_catalog', 'information_schema')",
    "sqlserver": "('sys', 'INFORMATION_SCHEMA')",
}


def list_tables(cfg: Config, conn: Any) -> list[dict[str, str]]:
    cur = conn.cursor()
    cur.execute(
        "SELECT table_schema, table_name, table_type FROM information_schema.tables "
        f"WHERE table_schema NOT IN {_SYSTEM[cfg.kind]} ORDER BY table_schema, table_name"
    )
    rows = cur.fetchmany(MAX_TABLES)
    return [{"schema": str(r[0]), "table": str(r[1]), "type": str(r[2])} for r in rows]


def columns(cfg: Config, conn: Any, schema: str, table: str) -> list[SourceColumn]:
    cur = conn.cursor()
    cur.execute(
        "SELECT column_name, data_type, numeric_precision, numeric_scale "
        "FROM information_schema.columns WHERE table_schema = %s AND table_name = %s "
        "ORDER BY ordinal_position",
        (schema, table),
    )
    mapper = _pg_type if isinstance(cfg, PostgresConfig) else _ms_type
    out = []
    for name, data_type, precision, scale in cur.fetchall():
        duck, as_text = mapper(str(data_type), precision, scale)
        out.append(SourceColumn(str(name), str(data_type), duck, as_text))
    if not out:
        raise _err("connector_not_found", "The table does not exist or cannot be seen.")
    return out


def select_statement(
    cfg: Config, schema: str, table: str, cols: list[SourceColumn], watermark: str | None
) -> str:
    text = "text" if isinstance(cfg, PostgresConfig) else "nvarchar(max)"
    parts = [
        f"CAST({quote(cfg, c.name)} AS {text})" if c.select_as_text else quote(cfg, c.name)
        for c in cols
    ]
    sql = f"SELECT {', '.join(parts)} FROM {quote(cfg, schema)}.{quote(cfg, table)}"
    if watermark is not None:
        sql += f" WHERE {quote(cfg, watermark)} >= %s"
    return sql


def fetch(conn: Any, sql: str, params: tuple[Any, ...]) -> Iterator[list[tuple[Any, ...]]]:
    cur = conn.cursor()
    cur.execute(sql, params)
    while True:
        rows = cur.fetchmany(BATCH)
        if not rows:
            return
        yield [tuple(_plain(v) for v in r) for r in rows]


def _plain(value: Any) -> Any:
    if isinstance(value, dt.datetime) and value.tzinfo is not None:
        return value.astimezone(dt.UTC)
    if isinstance(value, Decimal | int | float | str | bool | dt.date) or value is None:
        return value
    return str(value)  # uuid.UUID and similar
