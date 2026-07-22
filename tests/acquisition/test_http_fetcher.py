import asyncio

import httpx
import pytest

from trusted_researcher.acquisition.http_fetcher import (
    COMPATIBILITY_USER_AGENT,
    USER_AGENT,
    SafeHTTPFetcher,
    robots_can_fetch,
)


def test_robots_wildcard_and_end_anchor_allow_json_api_but_deny_other_paths() -> None:
    body = b"User-agent: *\nAllow: /*.json$\nAllow: /*.json?*$\nDisallow: /\n"
    assert robots_can_fetch(
        body,
        USER_AGENT,
        "https://hacker-news.firebaseio.com/v0/item/8863.json",
    )
    assert robots_can_fetch(
        body,
        USER_AGENT,
        "https://hacker-news.firebaseio.com/v0/item/8863.json?print=1",
    )
    assert not robots_can_fetch(
        body,
        USER_AGENT,
        "https://hacker-news.firebaseio.com/v0/item/8863",
    )


def test_robots_longest_match_and_allow_wins_equal_length() -> None:
    body = "User-agent: *\nDisallow: /private/*\nAllow: /private/public$\n"
    assert robots_can_fetch(body, USER_AGENT, "https://example.com/private/public")
    assert not robots_can_fetch(body, USER_AGENT, "https://example.com/private/secret")


@pytest.mark.asyncio
async def test_cached_robots_body_is_re_evaluated_for_each_path() -> None:
    calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(
            200,
            text="User-agent: *\nAllow: /\nDisallow: /*/help\n",
            request=request,
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        fetcher = SafeHTTPFetcher(client, allowed_domains={"1.1.1.1"})
        denied = await fetcher.check_robots("https://1.1.1.1/zh-Hant/help/privacy")
        allowed = await fetcher.check_robots("https://1.1.1.1/help/privacy")

    assert denied.decision == "deny"
    assert allowed.decision == "allow"
    assert calls == 1


@pytest.mark.asyncio
async def test_robots_and_document_retry_transient_5xx() -> None:
    calls: list[str] = []
    responses = iter(
        [
            httpx.Response(502, text="temporary robots failure"),
            httpx.Response(200, text="User-agent: *\nAllow: /"),
            httpx.Response(502, text="temporary page failure"),
            httpx.Response(200, text="<html><body><p>Recovered evidence page.</p></body></html>"),
        ]
    )

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request.url.path)
        response = next(responses)
        response.request = request
        response.headers["content-type"] = "text/html"
        return response

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        fetcher = SafeHTTPFetcher(client, allowed_domains={"1.1.1.1"}, max_transient_retries=1)
        page = await fetcher.fetch("https://1.1.1.1/report")

    assert page.status_code == 200
    assert calls == ["/robots.txt", "/robots.txt", "/report", "/report"]
    assert [item["user_agent_profile"] for item in fetcher.request_trace] == [
        "identity",
        "curl_compatible_identity",
        "identity",
        "curl_compatible_identity",
    ]


@pytest.mark.asyncio
async def test_transport_timeout_retries_with_transparent_compatibility_identity() -> None:
    seen_user_agents: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen_user_agents.append(request.headers["user-agent"])
        if request.url.path == "/robots.txt" and len(seen_user_agents) == 1:
            raise httpx.ReadTimeout("edge stalled", request=request)
        if request.url.path == "/robots.txt":
            return httpx.Response(200, text="User-agent: *\nAllow: /", request=request)
        return httpx.Response(200, text="evidence", request=request)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        fetcher = SafeHTTPFetcher(client, allowed_domains={"1.1.1.1"}, max_transient_retries=1)
        page = await fetcher.fetch("https://1.1.1.1/report")

    assert page.body == b"evidence"
    assert seen_user_agents == [USER_AGENT, COMPATIBILITY_USER_AGENT, USER_AGENT]
    assert fetcher.request_trace[0]["error_type"] == "ReadTimeout"


@pytest.mark.asyncio
async def test_total_request_deadline_retries_a_trickling_response() -> None:
    report_calls = 0

    class SlowStream(httpx.AsyncByteStream):
        async def __aiter__(self):
            await asyncio.sleep(0.05)
            yield b"too late"

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal report_calls
        if request.url.path == "/robots.txt":
            return httpx.Response(200, text="User-agent: *\nAllow: /", request=request)
        report_calls += 1
        if report_calls == 1:
            return httpx.Response(200, stream=SlowStream(), request=request)
        return httpx.Response(200, content=b"recovered", request=request)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        fetcher = SafeHTTPFetcher(
            client,
            allowed_domains={"1.1.1.1"},
            max_transient_retries=1,
            max_request_seconds=0.02,
        )
        page = await fetcher.fetch("https://1.1.1.1/report")

    assert page.body == b"recovered"
    assert report_calls == 2
    assert any(item.get("error_type") == "ReadTimeout" for item in fetcher.request_trace)
