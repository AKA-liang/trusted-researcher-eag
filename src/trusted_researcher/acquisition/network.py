"""HTTP transport that connects to the exact IPs approved by the URL guard."""

from __future__ import annotations

import ssl
from collections.abc import Iterable
from typing import Any

import httpcore
import httpx

from .security import HostResolver, URLGuardPolicy, resolve_and_validate_host


class PinnedAsyncNetworkBackend(httpcore.AsyncNetworkBackend):
    """Resolve once, validate every answer, then connect by numeric address.

    TLS still receives the original hostname from httpcore, so certificate and
    SNI validation remain correct while the TCP connection cannot perform a
    second, potentially rebound DNS lookup.
    """

    def __init__(
        self,
        *,
        policy: URLGuardPolicy | None = None,
        resolver: HostResolver = resolve_and_validate_host,
        backend: httpcore.AsyncNetworkBackend | None = None,
    ) -> None:
        self.policy = policy or URLGuardPolicy()
        self.resolver = resolver
        self.backend = backend or httpcore.AnyIOBackend()

    async def connect_tcp(
        self,
        host: str,
        port: int,
        timeout: float | None = None,
        local_address: str | None = None,
        socket_options: Iterable[tuple[int, int, int | bytes]] | None = None,
    ) -> httpcore.AsyncNetworkStream:
        addresses = await self.resolver(host, port, self.policy)
        per_address_timeout = (
            max(1.0, timeout / len(addresses)) if timeout is not None and len(addresses) > 1 else timeout
        )
        last_error: Exception | None = None
        for address in addresses:
            try:
                return await self.backend.connect_tcp(
                    address,
                    port,
                    timeout=per_address_timeout,
                    local_address=local_address,
                    socket_options=socket_options,
                )
            except Exception as error:  # the next validated address may still work
                last_error = error
        assert last_error is not None
        raise last_error

    async def connect_unix_socket(
        self,
        path: str,
        timeout: float | None = None,
        socket_options: Iterable[tuple[int, int, int | bytes]] | None = None,
    ) -> httpcore.AsyncNetworkStream:
        raise httpcore.UnsupportedProtocol("Unix sockets are disabled for public acquisition")

    async def sleep(self, seconds: float) -> None:
        await self.backend.sleep(seconds)


class PinnedAsyncHTTPTransport(httpx.AsyncHTTPTransport):
    """HTTPX transport backed by :class:`PinnedAsyncNetworkBackend`."""

    def __init__(
        self,
        *,
        verify: ssl.SSLContext | str | bool = True,
        cert: Any = None,
        limits: httpx.Limits = httpx.Limits(max_connections=20, max_keepalive_connections=10),
        retries: int = 0,
        policy: URLGuardPolicy | None = None,
        resolver: HostResolver = resolve_and_validate_host,
        backend: httpcore.AsyncNetworkBackend | None = None,
    ) -> None:
        ssl_context = httpx.create_ssl_context(verify=verify, cert=cert, trust_env=False)
        self._pool = httpcore.AsyncConnectionPool(
            ssl_context=ssl_context,
            max_connections=limits.max_connections,
            max_keepalive_connections=limits.max_keepalive_connections,
            keepalive_expiry=limits.keepalive_expiry,
            http1=True,
            http2=False,
            retries=retries,
            network_backend=PinnedAsyncNetworkBackend(policy=policy, resolver=resolver, backend=backend),
        )


def create_pinned_async_client(
    *,
    timeout: httpx.Timeout | float = 20.0,
    limits: httpx.Limits = httpx.Limits(max_connections=20, max_keepalive_connections=10),
) -> httpx.AsyncClient:
    return httpx.AsyncClient(
        timeout=timeout,
        limits=limits,
        transport=PinnedAsyncHTTPTransport(limits=limits),
        follow_redirects=False,
        trust_env=False,
    )
