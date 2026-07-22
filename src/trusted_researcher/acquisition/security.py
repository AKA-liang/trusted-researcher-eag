"""URL validation primitives used before each request and redirect."""

from __future__ import annotations

import asyncio
import ipaddress
import socket
from dataclasses import dataclass
from collections.abc import Awaitable, Callable
from typing import Any
from urllib.parse import urlsplit

import httpx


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

    # Keep resolver preference order.  CDN DNS answers are commonly ordered by
    # proximity/health; sorting numerically can put unreachable edge nodes
    # first and turn a healthy origin into a false timeout.  De-duplication is
    # stable and every retained address is still validated below.
    addresses = list(dict.fromkeys(record[4][0] for record in records))
    if not addresses:
        raise URLSecurityError(f"hostname returned no addresses: {normalized}")
    for address in addresses:
        _validate_address(address, policy)
    return tuple(addresses)


HostResolver = Callable[[str, int, URLGuardPolicy], Awaitable[tuple[str, ...]]]


class ResilientHostResolver:
    """Use system DNS first, then a fixed public DoH resolver when DNS is synthetic.

    VPN/TUN clients commonly return addresses from 198.18.0.0/15 and translate
    them later.  Such fake IPs must never pass the SSRF guard or become pinned
    destinations.  The fallback obtains real DNS answers over HTTPS, validates
    every address as globally routable, and returns only those numeric targets.
    """

    def __init__(
        self,
        *,
        doh_endpoint: str = "https://dns.google/resolve",
        doh_transport: httpx.AsyncBaseTransport | None = None,
        timeout_seconds: float = 10.0,
        max_addresses: int = 6,
    ) -> None:
        self.doh_endpoint = doh_endpoint
        self.doh_transport = doh_transport
        self.timeout_seconds = timeout_seconds
        self.max_addresses = max_addresses
        self._cache: dict[tuple[str, int], tuple[str, ...]] = {}
        self.events: list[dict[str, Any]] = []

    async def __call__(
        self,
        host: str,
        port: int,
        policy: URLGuardPolicy,
    ) -> tuple[str, ...]:
        normalized = host.rstrip(".").lower()
        key = (normalized, port)
        if key in self._cache:
            return self._cache[key]

        try:
            literal = ipaddress.ip_address(normalized)
        except ValueError:
            literal = None
        if literal is not None:
            _validate_address(normalized, policy)
            result = (literal.compressed,)
            self._cache[key] = result
            return result
        if normalized == "localhost" or normalized.endswith(".localhost") or normalized.endswith(".local"):
            raise URLSecurityError("local hostnames are not allowed")

        try:
            result = await resolve_and_validate_host(normalized, port, policy)
        except URLSecurityError as system_error:
            result = await self._resolve_doh(normalized, policy, system_error)
            source = "doh_fallback"
        else:
            source = "system"
        self._cache[key] = result
        self.events.append(
            {
                "host": normalized,
                "port": port,
                "source": source,
                "validated_addresses": list(result),
            }
        )
        return result

    async def _resolve_doh(
        self,
        host: str,
        policy: URLGuardPolicy,
        system_error: URLSecurityError,
    ) -> tuple[str, ...]:
        answers: list[str] = []
        try:
            async with httpx.AsyncClient(
                timeout=self.timeout_seconds,
                transport=self.doh_transport,
                trust_env=False,
            ) as client:
                for record_type, record_number in (("A", 1), ("AAAA", 28)):
                    response = await client.get(
                        self.doh_endpoint,
                        params={"name": host, "type": record_type},
                        headers={"Accept": "application/dns-json"},
                    )
                    response.raise_for_status()
                    payload = response.json()
                    if not isinstance(payload, dict) or payload.get("Status") not in {0, None}:
                        continue
                    records = payload.get("Answer", [])
                    if not isinstance(records, list):
                        continue
                    for item in records:
                        if not isinstance(item, dict) or item.get("type") != record_number:
                            continue
                        address = item.get("data")
                        if isinstance(address, str):
                            answers.append(address)
        except (httpx.HTTPError, ValueError) as error:
            raise URLSecurityError(
                f"public DNS fallback failed for {host}: {type(error).__name__}"
            ) from system_error

        addresses = list(dict.fromkeys(answers))[: self.max_addresses]
        if not addresses:
            raise URLSecurityError(f"public DNS fallback returned no addresses: {host}") from system_error
        for address in addresses:
            _validate_address(address, policy)
        return tuple(addresses)
