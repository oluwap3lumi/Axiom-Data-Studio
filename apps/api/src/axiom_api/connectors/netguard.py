"""Where connectors may connect (P8.4): protection against server-side request forgery.

A connector names a host chosen by a project editor. Without checks, an editor of a server
deployment could make Axiom connect to internal services, Axiom's own metadata database or
a cloud metadata endpoint (169.254.169.254) and read the answer back as a dataset.

* The host is resolved once; **every** address it resolves to must be allowed, and the
  connection is made to one of those checked addresses (the driver gets the open socket),
  so a second DNS answer cannot redirect it (DNS rebinding).
* Server mode: only public (globally routable) addresses, unless the host name, address
  or network is in ``AXIOM_CONNECTOR_ALLOWED_HOSTS``. Local mode (one user, who is also the
  operator): any address.
* Always refused, even if allow-listed: Axiom's own metadata database, object store and
  API endpoints.
* HTTP redirects are not followed; pages of a REST source must stay on the same origin.
"""

from __future__ import annotations

import ipaddress
import socket
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from urllib.parse import urlsplit

from axiom_engine.errors import EngineError

IpAddress = ipaddress.IPv4Address | ipaddress.IPv6Address
Resolver = Callable[[str, int], list[str]]


class TargetRefusedError(EngineError):
    def __init__(self, reason: str, host: str) -> None:
        super().__init__(
            "connector_target_refused",
            "Axiom does not connect to this address.",
            {"host": host[:100], "reason": reason},
        )


def system_resolver(host: str, port: int) -> list[str]:
    try:
        infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except socket.gaierror as exc:
        raise EngineError(
            "connector_unreachable", "The host name could not be resolved.", {"host": host[:100]}
        ) from exc
    return [str(info[4][0]) for info in infos]


@dataclass(frozen=True)
class NetPolicy:
    allow_private: bool
    allowed: tuple[str, ...] = ()  # host names, addresses or networks (CIDR)
    reserved: tuple[tuple[str, int], ...] = ()  # Axiom's own endpoints (host, port)
    resolver: Resolver = field(default=system_resolver, compare=False)

    def _listed(self, host: str, ip: IpAddress) -> bool:
        for entry in self.allowed:
            if entry.lower() == host.lower():
                return True
            try:
                if ip in ipaddress.ip_network(entry, strict=False):
                    return True
            except ValueError:
                continue
        return False

    def check(self, host: str, port: int) -> list[IpAddress]:
        """The addresses to connect to, or ``TargetRefusedError``."""
        addresses = [
            _plain(ipaddress.ip_address(a.split("%")[0])) for a in self.resolver(host, port)
        ]
        if not addresses:
            raise TargetRefusedError("no_address", host)
        reserved = set()
        for r_host, r_port in self.reserved:
            if r_port != port:
                continue
            try:
                reserved |= {
                    _plain(ipaddress.ip_address(a.split("%")[0]))
                    for a in self.resolver(r_host, r_port)
                }
            except EngineError:
                continue
        for ip in addresses:
            if ip in reserved:
                raise TargetRefusedError("axiom_service", host)
            if ip.is_multicast or ip.is_unspecified:
                raise TargetRefusedError("not_routable", host)
            # Link-local holds cloud metadata services (169.254.169.254, fd00:ec2::254 is
            # unique-local): refused in every mode unless allow-listed.
            if ip.is_link_local and not self._listed(host, ip):
                raise TargetRefusedError("link_local", host)
            if not ip.is_global and not self.allow_private and not self._listed(host, ip):
                raise TargetRefusedError("private_address", host)
        return addresses

    def connect(self, host: str, port: int, timeout: float) -> socket.socket:
        """A TCP connection to a checked address of ``host``."""
        last: OSError | None = None
        for ip in self.check(host, port):
            try:
                return socket.create_connection((str(ip), port), timeout=timeout)
            except OSError as exc:
                last = exc
        raise EngineError(
            "connector_unreachable",
            "Could not connect to the host.",
            {"host": host[:100], "port": port, "reason": type(last).__name__ if last else "none"},
        )


def _plain(ip: IpAddress) -> IpAddress:
    """IPv4-mapped IPv6 (::ffff:10.0.0.1) is judged as the IPv4 address it is."""
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        return ip.ipv4_mapped
    return ip


def endpoints(urls: Iterable[str | None], defaults: dict[str, int]) -> tuple[tuple[str, int], ...]:
    out: list[tuple[str, int]] = []
    for url in urls:
        if not url:
            continue
        parts = urlsplit(url)
        if parts.hostname:
            out.append((parts.hostname, parts.port or defaults.get(parts.scheme, 0)))
    return tuple(out)
