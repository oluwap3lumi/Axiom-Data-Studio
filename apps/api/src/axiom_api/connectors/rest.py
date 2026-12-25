"""Read-only REST/JSON source (P8.4).

* GET only, JSON responses only, no redirects followed.
* Every request goes to an address checked by ``netguard``: the URL is rewritten to the
  checked IP, with the original host in the ``Host`` header and as the TLS server name, so
  certificates are still verified for the real host name and a second DNS answer cannot
  redirect the request.
* Pages (``Link`` headers, cursors, page numbers or offsets) must stay on the base URL's
  scheme, host and port. Page count, response size, total bytes and rows are limited.
* Records are flat JSON objects; nested values are stored as JSON text. A column whose
  values have mixed types is stored as text, and the load reports it.
"""

from __future__ import annotations

import ipaddress
import json
import re
from collections.abc import Iterator
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlencode, urljoin, urlsplit, urlunsplit

import httpx

from axiom_api.connectors.contracts import (
    CursorPages,
    LinkPages,
    OffsetPages,
    PageNumbers,
    RestConfig,
    RestSource,
)
from axiom_api.connectors.netguard import NetPolicy
from axiom_engine.errors import EngineError

_LINK_NEXT = re.compile(r'<([^>]+)>\s*;\s*rel="?next"?', re.IGNORECASE)


@dataclass(frozen=True)
class RestAccess:
    policy: NetPolicy
    token: str | None
    timeout_s: int
    ca_file: str | None
    max_response_bytes: int


def _origin(url: str) -> tuple[str, str, int]:
    p = urlsplit(url)
    return (p.scheme, (p.hostname or "").lower(), p.port or (443 if p.scheme == "https" else 80))


def _dig(body: Any, path: list[str]) -> Any:
    for key in path:
        if isinstance(body, dict) and key in body:
            body = body[key]
        else:
            return None
    return body


class RestClient:
    def __init__(self, cfg: RestConfig, access: RestAccess) -> None:
        self.cfg = cfg
        self.access = access
        self.origin = _origin(cfg.base_url)
        verify: Any = True
        if access.ca_file:
            import ssl  # noqa: PLC0415

            verify = ssl.create_default_context(cafile=access.ca_file)
            verify.minimum_version = ssl.TLSVersion.TLSv1_2
        self._client = httpx.Client(
            timeout=access.timeout_s, follow_redirects=False, verify=verify, trust_env=False
        )
        self.bytes_read = 0

    def close(self) -> None:
        self._client.close()

    def probe(self, url: str) -> int:
        """Health check over a verified connection. The API counts as reachable when it
        answers at all, except credential refusals (401/403, raised as connector_auth_failed)
        and server errors (5xx)."""
        try:
            self.get(url)
        except EngineError as exc:
            status = exc.details.get("status")
            if exc.code == "connector_http_error" and isinstance(status, int) and status < 500:
                return status
            if exc.code == "connector_not_json":
                return 200
            raise
        return 200

    def get(self, url: str) -> tuple[Any, httpx.Headers]:
        if _origin(url) != self.origin:
            raise EngineError(
                "connector_target_refused",
                "A page link pointed to a different site and was not followed.",
                {"reason": "other_origin"},
            )
        parts = urlsplit(url)
        host = parts.hostname or ""
        addresses = self.access.policy.check(host, self.origin[2])
        for i, ip in enumerate(addresses):
            try:
                return self._fetch(url, ip)
            except EngineError as exc:  # e.g. "localhost": ::1 refused, 127.0.0.1 listening
                if exc.code != "connector_unreachable" or i == len(addresses) - 1:
                    raise
        raise AssertionError("unreachable")

    def _fetch(
        self, url: str, ip: ipaddress.IPv4Address | ipaddress.IPv6Address
    ) -> tuple[Any, httpx.Headers]:
        """One GET to a checked address: the URL names the address, the Host header and TLS
        (SNI and certificate check) name the host."""
        parts = urlsplit(url)
        host = parts.hostname or ""
        port = self.origin[2]
        ip_host = f"[{ip}]" if isinstance(ip, ipaddress.IPv6Address) else str(ip)
        pinned = urlunsplit((parts.scheme, f"{ip_host}:{port}", parts.path, parts.query, ""))
        headers = {"Host": parts.netloc, "Accept": "application/json"}
        if self.access.token is not None:
            scheme = self.cfg.auth_scheme
            headers[self.cfg.auth_header] = (
                f"{scheme} {self.access.token}" if scheme else self.access.token
            )
        try:
            with self._client.stream(
                "GET", pinned, headers=headers, extensions={"sni_hostname": host}
            ) as resp:
                if 300 <= resp.status_code < 400:
                    raise EngineError(
                        "connector_redirect_refused",
                        "The API answered with a redirect, which Axiom does not follow.",
                        {"status": resp.status_code},
                    )
                if resp.status_code in (401, 403):
                    raise EngineError(
                        "connector_auth_failed",
                        "The API refused the credentials.",
                        {"status": resp.status_code},
                    )
                if resp.status_code >= 400:
                    raise EngineError(
                        "connector_http_error",
                        "The API answered with an error.",
                        {"status": resp.status_code},
                    )
                ctype = resp.headers.get("content-type", "").split(";")[0].strip().lower()
                if not (ctype == "application/json" or ctype.endswith("+json")):
                    raise EngineError(
                        "connector_not_json",
                        "The API did not answer with JSON.",
                        {"content_type": ctype[:80]},
                    )
                chunks: list[bytes] = []
                size = 0
                for chunk in resp.iter_bytes():
                    size += len(chunk)
                    if size > self.access.max_response_bytes:
                        raise EngineError(
                            "connector_limit_exceeded",
                            "An API response was larger than the limit.",
                            {"max_bytes": self.access.max_response_bytes},
                        )
                    chunks.append(chunk)
                self.bytes_read += size
                headers_out = resp.headers
        except httpx.TimeoutException as exc:
            raise EngineError("connector_timeout", "The API did not answer in time.") from exc
        except httpx.ConnectError as exc:
            tls = "SSL" in type(exc.__cause__ or exc).__name__ or "certificate" in str(exc).lower()
            if tls:
                raise EngineError(
                    "connector_tls_failed", "The TLS connection to the API failed."
                ) from exc
            raise EngineError("connector_unreachable", "The API could not be reached.") from exc
        except httpx.HTTPError as exc:
            raise EngineError(
                "connector_unreachable", "The API request failed.", {"reason": type(exc).__name__}
            ) from exc
        try:
            return json.loads(b"".join(chunks)), headers_out
        except (ValueError, UnicodeDecodeError) as exc:
            raise EngineError("connector_not_json", "The API answer is not valid JSON.") from exc


def first_url(cfg: RestConfig, src: RestSource, extra: dict[str, str]) -> str:
    query = urlencode({**src.params, **extra})
    return f"{cfg.base_url}{src.path}" + (f"?{query}" if query else "")


def pages(client: RestClient, src: RestSource, since: str | None) -> Iterator[list[dict[str, Any]]]:
    """Yields the records of each page."""
    p = src.pagination
    extra: dict[str, str] = {}
    if since is not None and src.since_param:
        extra[src.since_param] = since
    if isinstance(p, PageNumbers):
        extra[p.page_param] = str(p.first_page)
        if p.size_param:
            extra[p.size_param] = str(p.size)
    if isinstance(p, OffsetPages):
        extra |= {p.offset_param: "0", p.limit_param: str(p.limit)}
    url: str | None = first_url(client.cfg, src, extra)
    n = 0
    offset = 0
    page_no = p.first_page if isinstance(p, PageNumbers) else 0
    while url is not None:
        n += 1
        if n > src.max_pages:
            raise EngineError(
                "connector_limit_exceeded",
                "The API returned more pages than the source allows.",
                {"max_pages": src.max_pages},
            )
        body, headers = client.get(url)
        records = _dig(body, src.records_path)
        if not isinstance(records, list) or not all(isinstance(r, dict) for r in records):
            raise EngineError(
                "connector_bad_records",
                "The records path does not point to a list of JSON objects.",
                {"page": n},
            )
        yield records
        url = None
        if isinstance(p, LinkPages):
            m = _LINK_NEXT.search(headers.get("link", ""))
            url = urljoin(client.cfg.base_url + "/", m.group(1)) if m else None
        elif isinstance(p, CursorPages):
            cursor = _dig(body, p.cursor_path)
            if cursor not in (None, ""):
                url = first_url(client.cfg, src, {**extra, p.cursor_param: str(cursor)})
        elif isinstance(p, PageNumbers) and records:
            page_no += 1
            url = first_url(client.cfg, src, {**extra, p.page_param: str(page_no)})
        elif isinstance(p, OffsetPages) and records:
            offset += len(records)
            url = first_url(client.cfg, src, {**extra, p.offset_param: str(offset)})


def flatten(record: dict[str, Any]) -> dict[str, Any]:
    """One level: nested objects and lists become JSON text."""
    return {
        str(k)[:128]: json.dumps(v, sort_keys=True, ensure_ascii=False)
        if isinstance(v, dict | list)
        else v
        for k, v in record.items()
    }
