from dataclasses import replace

import httpx
import pytest

from trusted_researcher.acquisition.browser_fetcher import BrowserPage, host_resolver_rules
from trusted_researcher.acquisition.contracts import RenderMode
from trusted_researcher.acquisition.http_fetcher import FetchFailure, FetchedPage, RobotsCheck
from trusted_researcher.acquisition.router import ContentFetcherRouter, assess_evidence_usability


ROBOTS = RobotsCheck("https://example.com/robots.txt", "allow", 200, b"User-agent: *\nAllow: /")
STATIC_SHELL = b"<html><head><script src='/app.js'></script></head><body><div id='root'></div></body></html>"
RENDERED = b"<html><body><main><h1>Team pricing</h1><p>The team plan costs $40 per user per month and includes privacy controls.</p></main></body></html>"


def static_page(body: bytes = RENDERED) -> FetchedPage:
    return FetchedPage(
        requested_url="https://example.com/",
        final_url="https://example.com/",
        redirect_chain=(),
        status_code=200,
        content_type="text/html",
        body=body,
        sha256="a" * 64,
        robots=ROBOTS,
    )


def browser_page(body: bytes = RENDERED) -> BrowserPage:
    return BrowserPage(
        requested_url="https://example.com/",
        final_url="https://example.com/",
        redirect_chain=(),
        status_code=200,
        content_type="text/html",
        body=body,
        sha256="b" * 64,
        robots=ROBOTS,
        response_header_subset={},
    )


class FakeStaticFetcher:
    def __init__(self, page: FetchedPage | None = None, error: Exception | None = None) -> None:
        self.page = page
        self.error = error

    async def fetch(self, url: str) -> FetchedPage:
        if self.error:
            raise self.error
        assert self.page is not None
        return self.page


class FakeBrowserFetcher:
    fetcher_version = "test"

    def __init__(self, page: BrowserPage) -> None:
        self.page = page
        self.calls = 0

    async def fetch(self, url: str) -> BrowserPage:
        self.calls += 1
        return self.page


def test_evidence_assessment_rejects_javascript_shell() -> None:
    assessment = assess_evidence_usability(STATIC_SHELL, content_type="text/html", source_url="https://example.com/")
    assert not assessment.evidence_usable
    assert assessment.reason == "no_evidence_blocks"


def test_browser_host_rules_are_deterministic() -> None:
    assert host_resolver_rules({"docs.cursor.com": "1.1.1.1", "cursor.com": "2.2.2.2"}) == (
        "MAP cursor.com 2.2.2.2, MAP docs.cursor.com 1.1.1.1"
    )


@pytest.mark.asyncio
async def test_good_static_page_does_not_start_browser() -> None:
    browser = FakeBrowserFetcher(browser_page())
    router = ContentFetcherRouter(FakeStaticFetcher(static_page()), browser)
    result = await router.fetch("https://example.com/")
    assert result.selected.render_mode is RenderMode.HTTP
    assert browser.calls == 0


@pytest.mark.asyncio
async def test_force_browser_skips_static_fetcher() -> None:
    browser = FakeBrowserFetcher(browser_page())
    router = ContentFetcherRouter(FakeStaticFetcher(error=AssertionError("static must not run")), browser)
    result = await router.fetch("https://example.com/", force_browser=True)
    assert result.selected.render_mode is RenderMode.BROWSER
    assert result.fallback_reason == "forced_browser"
    assert browser.calls == 1


@pytest.mark.asyncio
async def test_javascript_shell_upgrades_to_browser() -> None:
    browser = FakeBrowserFetcher(browser_page())
    router = ContentFetcherRouter(FakeStaticFetcher(static_page(STATIC_SHELL)), browser)
    result = await router.fetch("https://example.com/")
    assert result.selected.render_mode is RenderMode.BROWSER
    assert result.fallback_reason == "no_evidence_blocks"
    assert len(result.attempts) == 2
    assert browser.calls == 1


@pytest.mark.asyncio
async def test_security_failure_never_falls_back_to_browser() -> None:
    browser = FakeBrowserFetcher(browser_page())
    router = ContentFetcherRouter(FakeStaticFetcher(error=FetchFailure("robots_denied", "deny")), browser)
    with pytest.raises(FetchFailure) as captured:
        await router.fetch("https://example.com/")
    assert captured.value.code == "robots_denied"
    assert browser.calls == 0


@pytest.mark.asyncio
async def test_transport_error_can_use_browser_fallback() -> None:
    browser = FakeBrowserFetcher(browser_page())
    router = ContentFetcherRouter(FakeStaticFetcher(error=httpx.ReadError("disconnected")), browser)
    result = await router.fetch("https://example.com/")
    assert result.selected.render_mode is RenderMode.BROWSER
    assert result.fallback_reason == "static_transport_error:ReadError"


@pytest.mark.asyncio
async def test_static_access_block_or_dynamic_route_404_can_use_browser() -> None:
    browser = FakeBrowserFetcher(browser_page())
    blocked = ContentFetcherRouter(
        FakeStaticFetcher(error=FetchFailure("http_error", "HTTP 403", status_code=403)), browser
    )
    result = await blocked.fetch("https://example.com/")
    assert result.selected.render_mode is RenderMode.BROWSER
    assert result.fallback_reason == "static_http_error:403"

    dynamic_route = ContentFetcherRouter(
        FakeStaticFetcher(error=FetchFailure("http_error", "HTTP 404", status_code=404)), browser
    )
    recovered = await dynamic_route.fetch("https://example.com/")
    assert recovered.selected.render_mode is RenderMode.BROWSER
    assert recovered.fallback_reason == "static_http_error:404"


@pytest.mark.asyncio
async def test_unusable_browser_result_is_an_explicit_failure() -> None:
    browser = FakeBrowserFetcher(browser_page(STATIC_SHELL))
    router = ContentFetcherRouter(FakeStaticFetcher(static_page(STATIC_SHELL)), browser)
    with pytest.raises(FetchFailure) as captured:
        await router.fetch("https://example.com/")
    assert captured.value.code == "evidence_unusable"
