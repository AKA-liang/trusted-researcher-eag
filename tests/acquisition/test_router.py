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


class AlternateStaticFetcher:
    async def fetch(self, url: str) -> FetchedPage:
        assert url == "https://cursor.com/docs/account/teams/pricing.md"
        return replace(
            static_page(
                b"# Team Pricing\n\nTeams Standard costs $40 per user per month and includes centralized administration."
            ),
            requested_url=url,
            final_url=url,
            content_type="text/markdown",
        )


class LocalizedRobotsStaticFetcher:
    async def fetch(self, url: str) -> FetchedPage:
        if url == "https://cursor.com/zh-Hant/help/security-and-privacy/privacy":
            raise FetchFailure("robots_denied", "localized path denied")
        assert url == "https://cursor.com/help/security-and-privacy/privacy"
        return replace(
            static_page(
                b"<html><body><main><h1>Privacy</h1><p>Privacy Mode has documented retention boundaries, abuse-detection exceptions, model-training limits, and administrator-controlled non-ZDR model settings.</p></main></body></html>"
            ),
            requested_url=url,
            final_url=url,
        )


class FakeBrowserFetcher:
    fetcher_version = "test"

    def __init__(self, page: BrowserPage) -> None:
        self.page = page
        self.calls = 0

    async def fetch(self, url: str) -> BrowserPage:
        self.calls += 1
        return self.page


class SequenceBrowserFetcher:
    fetcher_version = "test"

    def __init__(self, pages: list[BrowserPage | Exception]) -> None:
        self.pages = iter(pages)
        self.calls = 0

    async def fetch(self, url: str) -> BrowserPage:
        self.calls += 1
        value = next(self.pages)
        if isinstance(value, Exception):
            raise value
        return value


def test_evidence_assessment_rejects_javascript_shell() -> None:
    assessment = assess_evidence_usability(STATIC_SHELL, content_type="text/html", source_url="https://example.com/")
    assert not assessment.evidence_usable
    assert assessment.reason == "no_evidence_blocks"


def test_evidence_assessment_rejects_javascript_anti_bot_challenge() -> None:
    challenge = b"<html><script>var x='acw_sc__v2';document.location.reload()</script></html>"
    assessment = assess_evidence_usability(
        challenge, content_type="text/html", source_url="https://static.sse.com.cn/file.pdf"
    )
    assert assessment.evidence_usable is False
    assert assessment.reason == "anti_bot_challenge"


def test_browser_recovered_pdf_is_routed_to_the_downstream_pdf_extractor() -> None:
    assessment = assess_evidence_usability(
        b"%PDF-1.7\nbody", content_type="application/pdf", source_url="https://example.com/file.pdf"
    )
    assert assessment.evidence_usable is True
    assert assessment.reason is None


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
async def test_javascript_challenge_can_upgrade_to_browser_recovered_pdf() -> None:
    challenge = b"<html><script>var x='acw_sc__v2';document.location.reload()</script></html>"
    recovered = replace(
        browser_page(b"%PDF-1.7\nbody"),
        final_url="https://example.com/prospectus.pdf",
        content_type="application/pdf",
    )
    browser = FakeBrowserFetcher(recovered)
    router = ContentFetcherRouter(FakeStaticFetcher(static_page(challenge)), browser)
    result = await router.fetch("https://example.com/prospectus.pdf")
    assert result.selected.render_mode is RenderMode.BROWSER
    assert result.selected.page.body.startswith(b"%PDF-")
    assert result.fallback_reason == "anti_bot_challenge"


@pytest.mark.asyncio
async def test_security_failure_never_falls_back_to_browser() -> None:
    browser = FakeBrowserFetcher(browser_page())
    router = ContentFetcherRouter(FakeStaticFetcher(error=FetchFailure("robots_denied", "deny")), browser)
    with pytest.raises(FetchFailure) as captured:
        await router.fetch("https://example.com/")
    assert captured.value.code == "robots_denied"
    assert browser.calls == 0


@pytest.mark.asyncio
async def test_localized_robots_denial_can_use_separately_allowed_canonical_path() -> None:
    browser = FakeBrowserFetcher(browser_page())
    router = ContentFetcherRouter(LocalizedRobotsStaticFetcher(), browser)
    result = await router.fetch(
        "https://cursor.com/zh-Hant/help/security-and-privacy/privacy"
    )
    assert result.selected.page.final_url == "https://cursor.com/help/security-and-privacy/privacy"
    assert result.fallback_reason == "primary_robots_denied;alternate_representation"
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
    assert browser.calls == 2
    assert len(captured.value.attempts) == 3


@pytest.mark.asyncio
async def test_unusable_browser_shell_is_retried_and_attempt_history_is_preserved() -> None:
    browser = SequenceBrowserFetcher([browser_page(STATIC_SHELL), browser_page(RENDERED)])
    router = ContentFetcherRouter(FakeStaticFetcher(error=AssertionError("static must not run")), browser)

    result = await router.fetch("https://example.com/", force_browser=True)

    assert browser.calls == 2
    assert len(result.attempts) == 2
    assert result.attempts[0].assessment.reason == "no_evidence_blocks"
    assert result.attempts[1].assessment.evidence_usable is True


@pytest.mark.asyncio
async def test_official_markdown_representation_recovers_after_browser_shells() -> None:
    browser = SequenceBrowserFetcher([browser_page(STATIC_SHELL), browser_page(STATIC_SHELL)])
    router = ContentFetcherRouter(AlternateStaticFetcher(), browser)

    result = await router.fetch("https://cursor.com/docs/account/teams/pricing", force_browser=True)

    assert result.selected.render_mode is RenderMode.HTTP
    assert result.selected.fetcher == "safe_http_alternate_representation"
    assert result.selected.page.final_url.endswith("pricing.md")
    assert result.selected.assessment.evidence_usable is True
    assert len(result.attempts) == 3


@pytest.mark.asyncio
async def test_transient_browser_timeout_is_retried() -> None:
    browser = SequenceBrowserFetcher(
        [FetchFailure("browser_timeout", "first attempt timed out"), browser_page(RENDERED)]
    )
    router = ContentFetcherRouter(FakeStaticFetcher(error=AssertionError("static must not run")), browser)

    result = await router.fetch("https://example.com/", force_browser=True)

    assert browser.calls == 2
    assert result.selected.assessment.evidence_usable is True


@pytest.mark.asyncio
async def test_browser_internal_error_page_is_retried() -> None:
    browser = SequenceBrowserFetcher(
        [
            FetchFailure("browser_invalid_final_url", "chrome error page"),
            browser_page(RENDERED),
        ]
    )
    router = ContentFetcherRouter(
        FakeStaticFetcher(error=AssertionError("static must not run")), browser
    )

    result = await router.fetch("https://example.com/", force_browser=True)

    assert browser.calls == 2
    assert result.selected.assessment.evidence_usable is True
