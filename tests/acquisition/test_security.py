import asyncio
import socket

import httpx
import pytest

from trusted_researcher.acquisition.security import (
    ResilientHostResolver,
    URLGuardPolicy,
    URLSecurityError,
    resolve_and_validate_url,
    validate_url_syntax,
)
from trusted_researcher.acquisition.security import resolve_and_validate_host


@pytest.mark.parametrize(
    "url",
    [
        "http://127.0.0.1/",
        "http://169.254.169.254/latest/meta-data/",
        "http://10.0.0.1/",
        "http://[::1]/",
        "http://localhost/",
        "http://service.local/",
        "https://user:password@example.com/",
        "https://example.com:8443/",
        "file:///etc/passwd",
    ],
)
def test_url_guard_rejects_local_credentials_and_ports(url: str) -> None:
    with pytest.raises(URLSecurityError):
        validate_url_syntax(url)


def test_url_guard_accepts_global_literal() -> None:
    assert asyncio.run(resolve_and_validate_url("https://1.1.1.1/path")) == (
        "1.1.1.1",
        443,
        ("1.1.1.1",),
    )


def test_host_resolution_preserves_validated_dns_preference_order(monkeypatch) -> None:
    def fake_getaddrinfo(host, port, type):
        return [
            (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("184.30.150.153", port)),
            (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("23.44.138.132", port)),
            (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("184.30.150.153", port)),
        ]

    monkeypatch.setattr(socket, "getaddrinfo", fake_getaddrinfo)
    assert asyncio.run(resolve_and_validate_host("example.com", 443)) == (
        "184.30.150.153",
        "23.44.138.132",
    )


@pytest.mark.asyncio
async def test_resilient_resolver_replaces_vpn_fake_ip_with_validated_doh_answers(monkeypatch) -> None:
    def fake_getaddrinfo(host, port, type):
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("198.18.0.17", port))]

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.params["type"] == "A":
            return httpx.Response(
                200,
                json={
                    "Status": 0,
                    "Answer": [
                        {"type": 1, "data": "23.215.7.10"},
                        {"type": 1, "data": "23.215.7.26"},
                    ],
                },
            )
        return httpx.Response(200, json={"Status": 0, "Answer": []})

    monkeypatch.setattr(socket, "getaddrinfo", fake_getaddrinfo)
    resolver = ResilientHostResolver(doh_transport=httpx.MockTransport(handler))
    result = await resolver("ir.mi.com", 443, URLGuardPolicy())
    assert result == ("23.215.7.10", "23.215.7.26")
    assert resolver.events == [
        {
            "host": "ir.mi.com",
            "port": 443,
            "source": "doh_fallback",
            "validated_addresses": ["23.215.7.10", "23.215.7.26"],
        }
    ]


@pytest.mark.asyncio
async def test_resilient_resolver_never_accepts_private_doh_answer(monkeypatch) -> None:
    def fake_getaddrinfo(host, port, type):
        raise socket.gaierror("synthetic DNS unavailable")

    def handler(_: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"Status": 0, "Answer": [{"type": 1, "data": "127.0.0.1"}]})

    monkeypatch.setattr(socket, "getaddrinfo", fake_getaddrinfo)
    resolver = ResilientHostResolver(doh_transport=httpx.MockTransport(handler))
    with pytest.raises(URLSecurityError, match="not globally routable"):
        await resolver("example.com", 443, URLGuardPolicy())
