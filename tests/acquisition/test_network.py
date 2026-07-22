import socket

import httpcore
import pytest

from trusted_researcher.acquisition.network import PinnedAsyncNetworkBackend
from trusted_researcher.acquisition.security import URLGuardPolicy, URLSecurityError, resolve_and_validate_host


class FakeStream(httpcore.AsyncNetworkStream):
    async def read(self, max_bytes: int, timeout: float | None = None) -> bytes:
        return b""

    async def write(self, buffer: bytes, timeout: float | None = None) -> None:
        return None

    async def aclose(self) -> None:
        return None

    async def start_tls(self, ssl_context, server_hostname=None, timeout=None):
        return self

    def get_extra_info(self, info: str):
        return None


class RecordingBackend(httpcore.AsyncNetworkBackend):
    def __init__(self) -> None:
        self.hosts: list[str] = []

    async def connect_tcp(self, host, port, timeout=None, local_address=None, socket_options=None):
        self.hosts.append(host)
        return FakeStream()

    async def connect_unix_socket(self, path, timeout=None, socket_options=None):
        raise AssertionError("must not connect to Unix sockets")

    async def sleep(self, seconds):
        return None


@pytest.mark.asyncio
async def test_pinned_backend_connects_by_validated_ip_not_hostname() -> None:
    async def resolver(host: str, port: int, policy: URLGuardPolicy) -> tuple[str, ...]:
        assert host == "example.com"
        assert port == 443
        return ("93.184.216.34",)

    delegate = RecordingBackend()
    backend = PinnedAsyncNetworkBackend(resolver=resolver, backend=delegate)
    await backend.connect_tcp("example.com", 443)
    assert delegate.hosts == ["93.184.216.34"]


@pytest.mark.asyncio
async def test_pinned_backend_rotates_validated_cdn_address_between_connections() -> None:
    resolution_count = 0

    async def resolver(host: str, port: int, policy: URLGuardPolicy) -> tuple[str, ...]:
        nonlocal resolution_count
        resolution_count += 1
        return ("184.30.150.153", "23.210.216.169")

    delegate = RecordingBackend()
    trace: list[dict[str, object]] = []
    backend = PinnedAsyncNetworkBackend(
        resolver=resolver,
        backend=delegate,
        connection_trace=trace,
    )
    await backend.connect_tcp("ir.example.com", 443)
    await backend.connect_tcp("ir.example.com", 443)
    assert delegate.hosts == ["184.30.150.153", "23.210.216.169"]
    assert resolution_count == 1
    assert [event["address"] for event in trace] == ["184.30.150.153", "23.210.216.169"]
    assert all(event["result"] == "connected" for event in trace)


@pytest.mark.asyncio
async def test_host_resolution_rejects_when_any_answer_is_private(monkeypatch) -> None:
    def fake_getaddrinfo(host, port, type):
        return [
            (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", port)),
            (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", port)),
        ]

    monkeypatch.setattr(socket, "getaddrinfo", fake_getaddrinfo)
    with pytest.raises(URLSecurityError):
        await resolve_and_validate_host("example.com", 443)
