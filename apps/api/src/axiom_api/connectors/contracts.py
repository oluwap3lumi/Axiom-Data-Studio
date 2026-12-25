"""Connector contracts (P8.4): connections, sources and load settings.

Shared by the API (validation of what users submit) and the connector jobs. Nothing here
holds a secret: a connection names a stored secret by id (``axiom_api.secrets_store``).
"""

from __future__ import annotations

import ipaddress
import re
from typing import Annotated, Literal
from urllib.parse import urlsplit

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

LOOPBACK_NAMES = frozenset({"localhost", "127.0.0.1", "::1"})
_HOST = re.compile(
    r"^(?=.{1,253}$)[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?(?:\.[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?)*$"
)
_NAME = re.compile(r"^[^\x00-\x1f]{1,128}$")  # SQL identifiers: quoted by Axiom, never spliced
_PARAM = re.compile(r"^[A-Za-z0-9_.\-\[\]]{1,64}$")


def is_loopback(host: str) -> bool:
    if host.lower() in LOOPBACK_NAMES:
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def _check_host(value: str) -> str:
    value = value.strip()
    try:
        ipaddress.ip_address(value)
    except ValueError:
        if not _HOST.match(value):
            raise ValueError("host must be a host name or an IP address") from None
    return value


class _Db(BaseModel):
    model_config = ConfigDict(extra="forbid")

    host: str
    port: int = Field(ge=1, le=65535)
    database: str = Field(min_length=1, max_length=128)
    user: str = Field(min_length=1, max_length=128)
    # "verify": TLS with certificate and host name checks (required off this computer).
    tls: Literal["verify", "off"] = "verify"

    @field_validator("host")
    @classmethod
    def _host(cls, value: str) -> str:
        return _check_host(value)

    @model_validator(mode="after")
    def _tls(self) -> _Db:
        if self.tls == "off" and not is_loopback(self.host):
            raise ValueError("TLS can be turned off only for a database on this computer")
        return self


class PostgresConfig(_Db):
    kind: Literal["postgresql"]
    port: int = Field(default=5432, ge=1, le=65535)


class SqlServerConfig(_Db):
    kind: Literal["sqlserver"]
    port: int = Field(default=1433, ge=1, le=65535)


class RestConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    kind: Literal["rest"]
    base_url: str = Field(max_length=500, description="https://host[:port][/base/path]")
    auth_header: str = Field(default="Authorization", pattern=r"^[A-Za-z0-9-]{1,64}$")
    # The header value is "<scheme> <secret>", or the secret alone if the scheme is empty.
    auth_scheme: str = Field(default="Bearer", pattern=r"^[A-Za-z0-9-]{0,32}$")

    @field_validator("base_url")
    @classmethod
    def _url(cls, value: str) -> str:
        value = value.rstrip("/")
        parts = urlsplit(value)
        if parts.username or parts.password or parts.query or parts.fragment:
            raise ValueError("base_url must not contain credentials, a query or a fragment")
        if not parts.hostname:
            raise ValueError("base_url needs a host")
        _check_host(parts.hostname)
        if parts.scheme != "https" and not (parts.scheme == "http" and is_loopback(parts.hostname)):
            raise ValueError("base_url must use https (http only on this computer)")
        if ".." in parts.path.split("/"):
            raise ValueError("base_url path must not contain '..'")
        return value


ConnectionConfig = Annotated[
    PostgresConfig | SqlServerConfig | RestConfig, Field(discriminator="kind")
]


class TableSource(BaseModel):
    model_config = ConfigDict(extra="forbid")

    kind: Literal["table"]
    schema_name: str = Field(pattern=_NAME.pattern)
    table: str = Field(pattern=_NAME.pattern)
    columns: list[Annotated[str, Field(pattern=_NAME.pattern)]] | None = Field(
        default=None, max_length=500, description="default: every column"
    )


class NoPages(BaseModel):
    model_config = ConfigDict(extra="forbid")
    style: Literal["none"]


class LinkPages(BaseModel):
    """RFC 8288 ``Link: <…>; rel="next"`` headers (same host only)."""

    model_config = ConfigDict(extra="forbid")
    style: Literal["link"]


class CursorPages(BaseModel):
    model_config = ConfigDict(extra="forbid")
    style: Literal["cursor"]
    cursor_path: list[str] = Field(min_length=1, max_length=10)  # where the next cursor is
    cursor_param: str = Field(pattern=_PARAM.pattern)


class PageNumbers(BaseModel):
    model_config = ConfigDict(extra="forbid")
    style: Literal["page"]
    page_param: str = Field(pattern=_PARAM.pattern)
    first_page: int = Field(default=1, ge=0)
    size_param: str | None = Field(default=None, pattern=_PARAM.pattern)
    size: int = Field(default=100, ge=1, le=10_000)


class OffsetPages(BaseModel):
    model_config = ConfigDict(extra="forbid")
    style: Literal["offset"]
    offset_param: str = Field(pattern=_PARAM.pattern)
    limit_param: str = Field(pattern=_PARAM.pattern)
    limit: int = Field(default=100, ge=1, le=10_000)


Pagination = Annotated[
    NoPages | LinkPages | CursorPages | PageNumbers | OffsetPages, Field(discriminator="style")
]


class RestSource(BaseModel):
    model_config = ConfigDict(extra="forbid")

    kind: Literal["rest"]
    path: str = Field(default="", max_length=300, description="appended to the base URL")
    params: dict[str, str] = Field(default_factory=dict, max_length=20)
    records_path: list[str] = Field(default_factory=list, max_length=10)  # [] = the body
    pagination: Pagination = Field(default_factory=lambda: NoPages(style="none"))
    max_pages: int = Field(default=100, ge=1, le=1000)
    # Incremental loads: send the last watermark in this query parameter.
    since_param: str | None = Field(default=None, pattern=_PARAM.pattern)

    @field_validator("path")
    @classmethod
    def _path(cls, value: str) -> str:
        if value and not value.startswith("/"):
            raise ValueError("path must start with '/'")
        if "//" in value or "?" in value or "#" in value or ".." in value.split("/"):
            raise ValueError("path must be a plain path (put query values in params)")
        return value

    @field_validator("params")
    @classmethod
    def _params(cls, value: dict[str, str]) -> dict[str, str]:
        for k, v in value.items():
            if not _PARAM.match(k) or len(v) > 500:
                raise ValueError("query parameter names are 1-64 safe characters, values ≤500")
        return value


Source = Annotated[TableSource | RestSource, Field(discriminator="kind")]


class LoadSpec(BaseModel):
    """How each load turns source rows into a new dataset version.

    * ``full``: the version holds exactly what the source returned.
    * ``incremental``: rows with a watermark at or after the last load's maximum are read
      and merged into the previous version by ``key_columns`` (the newer row wins). Rows
      deleted in the source are **not** removed (no change data capture).
    * Schema drift (``additive``, the default): new columns are accepted (older rows get
      nulls); removed or retyped columns fail the load. ``strict``: any change fails.
    """

    model_config = ConfigDict(extra="forbid")

    mode: Literal["full", "incremental"] = "full"
    key_columns: list[Annotated[str, Field(pattern=_NAME.pattern)]] = Field(
        default_factory=list, max_length=10
    )
    watermark_column: str | None = Field(default=None, pattern=_NAME.pattern)
    drift_policy: Literal["additive", "strict"] = "additive"

    @model_validator(mode="after")
    def _incremental(self) -> LoadSpec:
        if self.mode == "incremental" and not (self.key_columns and self.watermark_column):
            raise ValueError("incremental loads need key_columns and a watermark_column")
        return self
