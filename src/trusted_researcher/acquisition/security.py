"""URL validation primitives used before each request and redirect."""

from __future__ import annotations

import asyncio
import ipaddress
import socket
from dataclasses import dataclass
from collections.abc import Awaitable, Callable
from urllib.parse import urlsplit


class URLSecurityError(ValueError):
    pass


@dataclass(frozen=True, slots=True)
class URLGuardPolicy:
    allowed_schemes: frozenset[str] = frozenset({"http", "https"})
    allowed_ports: frozenset[int] = frozenset({80, 443})
    reject_non_global_addresses: bool = True


def _validate_address(address: str, policy: URLGuardPolicy) -> ipaddress.IPv4Address | ipaddress.IPv6Address:
    parsed = ipaddress.ip_address(address)
    if policy.reject_non_global_addresses and not parsed.is_global:
        raise URLSecurityError(f"target address is not globally routable: {parsed.compressed}")
    return parsed


def validate_url_syntax(url: str, policy: URLGuardPolicy | None = None) -> tuple[str, int]:
    policy = policy or URLGuardPolicy()
    parts = urlsplit(url.strip())
    if parts.scheme.lower() not in policy.allowed_schemes:
        raise URLSecurityError("URL scheme is not allowed")
    if not parts.hostname:
        raise URLSecurityError("URL hostname is required")
    if parts.username is not None or parts.password is not None:
        raise URLSecurityError("URL credentials are not allowed")

    host = parts.hostname.rstrip(".").lower()
    if host == "localhost" or host.endswith(".localhost") or host.endswith(".local"):
        raise URLSecurityError("local hostnames are not allowed")

    port = parts.port or (443 if parts.scheme.lower() == "https" else 80)
    if port not in policy.allowed_ports:
        raise URLSecurityError(f"target port is not allowed: {port}")

    try:
        literal = ipaddress.ip_address(host)
    except ValueError:
        literal = None
    if literal is not None:
        _validate_address(host, policy)
    return host, port


async def resolve_and_validate_url(
    url: str, policy: URLGuardPolicy | None = None
) -> tuple[str, int, tuple[str, ...]]:
    """Resolve a URL and reject it when any returned address is non-global.

    Fetchers must still bind the request to one of the validated addresses and
    repeat this check after every redirect to resist DNS rebinding.
    """

    policy = policy or URLGuardPolicy()
    host, port = validate_url_syntax(url, policy)
    addresses = await resolve_and_validate_host(host, port, policy)
    return host, port, addresses


async def resolve_and_validate_host(
    host: str, port: int, policy: URLGuardPolicy | None = None
) -> tuple[str, ...]:
    """Resolve a network target and return only globally routable addresses."""

    policy = policy or URLGuardPolicy()
    normalized = host.rstrip(".").lower()
    try:
        literal = ipaddress.ip_address(normalized)
    except ValueError:
        literal = None
    if literal is not None:
        _validate_address(normalized, policy)
        return (literal.compressed,)

    def resolve() -> list[tuple]:
        return socket.getaddrinfo(normalized, port, type=socket.SOCK_STREAM)

    try:
        records = await asyncio.to_thread(resolve)
    except socket.gaierror as exc:
        raise URLSecurityError(f"hostname resolution failed: {normalized}") from exc

    addresses = sorted(
        {record[4][0] for record in records},
        key=lambda value: (ipaddress.ip_address(value).version, ipaddress.ip_address(value).packed),
    )
    if not addresses:
        raise URLSecurityError(f"hostname returned no addresses: {normalized}")
    for address in addresses:
        _validate_address(address, policy)
    return tuple(addresses)


HostResolver = Callable[[str, int, URLGuardPolicy], Awaitable[tuple[str, ...]]]
