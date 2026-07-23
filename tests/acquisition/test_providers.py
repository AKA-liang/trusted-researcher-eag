import asyncio
import json

import httpx
import pytest

from trusted_researcher.acquisition.contracts import SearchQuery, SearchVertical
from trusted_researcher.acquisition.providers.base import ProviderError
from trusted_researcher.acquisition.providers.bocha import BochaProvider
from trusted_researcher.acquisition.providers.brave import BraveProvider, brave_search_language
from trusted_researcher.acquisition.providers.exa import ExaProvider
from trusted_researcher.acquisition.providers.searxng import SearXNGProvider
from trusted_researcher.governance import OutboundDataClass


def run_provider(provider_type, handler, *args):
    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            provider = provider_type(client, *args)
            return await provider.search(SearchQuery(id="Q1", text="official pricing", count=5))

    return asyncio.run(run())


def assert_candidate_contract(page, provider: str) -> None:
    assert page.provider == provider
    assert len(page.candidates) == 1
    item = page.candidates[0]
    assert item.url == "https://example.com/pricing"
    assert item.snippet == "Official price"
    assert item.snippet_is_evidence is False


def test_bocha_adapter() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.headers["authorization"] == "Bearer secret"
        assert json.loads(request.content)["summary"] is False
        return httpx.Response(
            200,
            json={"log_id": "b1", "data": {"webPages": {"value": [
                {"name": "Pricing", "url": "https://example.com/pricing?utm_source=x", "snippet": "Official price"}
            ]}}},
        )

    page = run_provider(BochaProvider, handler, "secret")
    assert_candidate_contract(page, "bocha")


def test_brave_adapter() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.headers["x-subscription-token"] == "secret"
        assert request.url.params["q"] == "official pricing"
        return httpx.Response(200, json={"web": {"results": [
            {"title": "Pricing", "url": "https://example.com/pricing", "description": "Official price"}
        ]}})

    page = run_provider(BraveProvider, handler, "secret")
    assert_candidate_contract(page, "brave")


def test_brave_news_vertical_uses_news_endpoint() -> None:
    async def run():
        def handler(request: httpx.Request) -> httpx.Response:
            assert request.url.path == "/res/v1/news/search"
            return httpx.Response(200, json={"results": [
                {
                    "title": "Latest milestone",
                    "url": "https://example.com/news",
                    "description": "Current update",
                    "age": "2026-07-20T00:00:00Z",
                }
            ]})

        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            return await BraveProvider(client, "secret").search(
                SearchQuery(id="Q-news", text="latest milestone", vertical=SearchVertical.NEWS)
            )

    page = asyncio.run(run())
    assert page.candidates[0].source_type_hint == "news_article"
    assert page.candidates[0].published_at_hint == "2026-07-20T00:00:00Z"


def test_brave_image_vertical_preserves_page_and_original_asset_metadata() -> None:
    async def run():
        def handler(request: httpx.Request) -> httpx.Response:
            assert request.url.path == "/res/v1/images/search"
            return httpx.Response(200, json={"results": [
                {
                    "title": "Factory milestone photo",
                    "url": "https://example.com/story",
                    "source": "example.com",
                    "page_fetched": "2026-07-20T00:00:00Z",
                    "thumbnail": {"src": "https://imgs.search.brave.com/thumb"},
                    "properties": {
                        "url": "https://example.com/photo.jpg",
                        "width": 1920,
                        "height": 1080,
                    },
                    "confidence": "high",
                }
            ]})

        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            return await BraveProvider(client, "secret").search(
                SearchQuery(id="Q-image", text="factory photo", vertical=SearchVertical.IMAGES)
            )

    page = asyncio.run(run())
    candidate = page.candidates[0]
    assert candidate.url == "https://example.com/story"
    assert candidate.source_type_hint == "image_source_page"
    assert candidate.provider_metadata["original_image_url"] == "https://example.com/photo.jpg"
    assert candidate.provider_metadata["image_width"] == 1920


@pytest.mark.parametrize(
    "language,expected",
    [
        ("zh-CN", "zh-hans"),
        ("zh-TW", "zh-hant"),
        ("ja-JP", "jp"),
        ("en-US", "en"),
        ("en-GB", "en-gb"),
        ("xx-UNKNOWN", None),
    ],
)
def test_brave_language_mapping_uses_api_enum(language: str, expected: str | None) -> None:
    assert brave_search_language(language) == expected


def test_exa_adapter() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.headers["x-api-key"] == "secret"
        assert json.loads(request.content)["numResults"] == 5
        return httpx.Response(200, json={"requestId": "e1", "results": [
            {"title": "Pricing", "url": "https://example.com/pricing", "text": "Official price"}
        ]})

    page = run_provider(ExaProvider, handler, "secret")
    assert_candidate_contract(page, "exa")


def test_searxng_adapter() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/search"
        assert request.url.params["format"] == "json"
        return httpx.Response(200, json={"results": [
            {"title": "Pricing", "url": "https://example.com/pricing", "content": "Official price", "engine": "bing"}
        ]})

    page = run_provider(SearXNGProvider, handler, "https://search.internal")
    assert_candidate_contract(page, "searxng")


def test_searxng_filters_zero_overlap_noise_and_reranks_relevant_results() -> None:
    def handler(_: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"results": [
            {"title": "Unrelated craft marketplace", "url": "https://noise.example/", "content": "Gift ideas", "engine": "bing"},
            {"title": "SK海力士股价波动分析", "url": "https://relevant.example/hynix", "content": "半导体市场", "engine": "bing"},
            {"title": "SK海力士", "url": "https://relevant.example/company", "content": "公司资料", "engine": "bing"},
        ]})

    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            return await SearXNGProvider(client, "https://search.internal").search(
                SearchQuery(id="Q1", text="SK海力士 股价 波动")
            )

    page = asyncio.run(run())
    assert [item.url for item in page.candidates] == [
        "https://relevant.example/hynix",
        "https://relevant.example/company",
    ]
    assert page.candidates[0].provider_metadata["lexical_relevance_score"] > 0


def test_searxng_retries_empty_default_with_explicit_stable_engines() -> None:
    calls = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(dict(request.url.params))
        if len(calls) == 1:
            return httpx.Response(200, json={"results": [], "unresponsive_engines": [["duckduckgo", "CAPTCHA"]]})
        assert request.url.params["engines"] == "naver,360search,bing"
        assert "categories" not in request.url.params
        return httpx.Response(
            200,
            json={"results": [{"title": "Pricing", "url": "https://example.com/pricing", "content": "Official price", "engine": "bing"}]},
        )

    page = run_provider(SearXNGProvider, handler, "https://search.internal")
    assert len(calls) == 2
    assert page.diagnostics["fallback_used"] is True
    assert page.diagnostics["first_unresponsive_engines"] == [["duckduckgo", "CAPTCHA"]]


def test_searxng_empty_default_and_fallback_is_a_diagnostic_failure() -> None:
    def handler(_: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"results": [], "unresponsive_engines": [["bing", "timeout"]]})

    with pytest.raises(ProviderError) as captured:
        run_provider(SearXNGProvider, handler, "https://search.internal")
    assert captured.value.code == "zero_candidates"
    assert captured.value.diagnostics["fallback_used"] is True


def test_searxng_simplifies_a_long_zero_recall_query() -> None:
    calls = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(dict(request.url.params))
        if len(calls) < 3:
            return httpx.Response(200, json={"results": []})
        assert request.url.params["q"] == "SK hynix stock large move event"
        return httpx.Response(
            200,
            json={"results": [{
                "url": "https://example.com/market-event",
                "title": "Market event",
                "content": "Full result",
                "engine": "bing",
            }]},
        )

    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            return await SearXNGProvider(client, "https://search.internal").search(
                SearchQuery(
                    id="Q1",
                    text="SK hynix stock large move event date volume coverage analysis",
                )
            )

    page = asyncio.run(run())
    assert page.candidates
    assert page.diagnostics["simplified_query_used"] is True
    assert page.diagnostics["attempted_query_count"] == 3


def test_searxng_simplification_drops_temporal_planner_boilerplate() -> None:
    assert SearXNGProvider._simplified_text(
        "latest current update as of 2026-07-22 SK海力士 历史 股价 冲击 事件 对比"
    ) == "SK海力士 历史 股价 冲击 事件 对比"


def test_searxng_uses_identifier_only_local_domain_fallback() -> None:
    calls = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(dict(request.url.params))
        if len(calls) < 3:
            return httpx.Response(200, json={"results": []})
        assert request.url.params["q"] == "000660 site:finance.naver.com"
        assert request.url.params["language"] == "all"
        assert request.url.params["engines"] == "naver"
        return httpx.Response(200, json={"results": [{
            "url": "https://finance.naver.com/item/main.naver?code=000660",
            "title": "SK hynix 000660",
            "content": "Market page",
            "engine": "naver",
        }]})

    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            return await SearXNGProvider(client, "https://search.internal").search(
                SearchQuery(
                    id="Q1",
                    text="SK海力士 000660.KS 历史股价",
                    include_domains=["finance.naver.com"],
                )
            )

    page = asyncio.run(run())
    assert page.candidates
    assert page.diagnostics["attempted_engines"][-1] == "naver"


@pytest.mark.parametrize(
    "vertical,category,engines",
    [
        (SearchVertical.NEWS, "news", "bing news,duckduckgo news,naver news"),
        (SearchVertical.IMAGES, "images", "bing images,duckduckgo images"),
    ],
)
def test_searxng_vertical_empty_result_uses_matching_fallback(vertical, category, engines) -> None:
    calls = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        if len(calls) == 1:
            assert request.url.params["categories"] == category
            return httpx.Response(200, json={"results": []})
        assert request.url.params["engines"] == engines
        return httpx.Response(200, json={"results": [{"url": "https://example.com/pricing", "title": "Pricing", "content": "Official price"}]})

    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            return await SearXNGProvider(client, "https://search.internal").search(
                SearchQuery(id="Q1", text="pricing", vertical=vertical)
            )

    assert asyncio.run(run()).candidates


@pytest.mark.parametrize("provider_type,args", [(BochaProvider, ("secret",)), (BraveProvider, ("secret",))])
def test_provider_errors_do_not_echo_response_body(provider_type, args) -> None:
    def handler(_: httpx.Request) -> httpx.Response:
        return httpx.Response(401, text="body-containing-secret")

    with pytest.raises(Exception) as captured:
        run_provider(provider_type, handler, *args)
    assert "body-containing-secret" not in str(captured.value)


def test_brave_usage_limit_error_keeps_only_actionable_safe_fields() -> None:
    def handler(_: httpx.Request) -> httpx.Response:
        return httpx.Response(
            402,
            json={
                "error": {
                    "code": "USAGE_LIMIT_EXCEEDED",
                    "detail": "secret-that-must-not-be-persisted",
                    "meta": {
                        "plan": "Search",
                        "current_spend": 5.0,
                        "usage_limit": 5.0,
                        "usage_limit_type": "monthly",
                        "account_token": "secret-that-must-not-be-persisted",
                    },
                }
            },
        )

    with pytest.raises(ProviderError) as captured:
        run_provider(BraveProvider, handler, "secret")
    error = captured.value
    assert error.code == "usage_limit_exceeded"
    assert error.status_code == 402
    assert error.diagnostics == {
        "provider_code": "USAGE_LIMIT_EXCEEDED",
        "plan": "Search",
        "current_spend": 5.0,
        "usage_limit": 5.0,
        "usage_limit_type": "monthly",
    }
    assert "monthly spend 5.0/5.0" in str(error)
    assert "secret-that-must-not-be-persisted" not in str(error)


def test_brave_invalid_token_is_classified_even_when_api_uses_http_422() -> None:
    def handler(_: httpx.Request) -> httpx.Response:
        return httpx.Response(422, json={"error": {"code": "SUBSCRIPTION_TOKEN_INVALID"}})

    with pytest.raises(ProviderError) as captured:
        run_provider(BraveProvider, handler, "secret")
    assert captured.value.code == "invalid_token"
    assert captured.value.diagnostics == {"provider_code": "SUBSCRIPTION_TOKEN_INVALID"}


def test_private_query_is_blocked_before_external_request_without_minimization() -> None:
    called = False

    def handler(_: httpx.Request) -> httpx.Response:
        nonlocal called
        called = True
        return httpx.Response(200, json={"results": []})

    async def run() -> None:
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            provider = ExaProvider(client, "secret")
            await provider.search(
                SearchQuery(
                    id="PRIVATE-Q1",
                    text="user private project details",
                    outbound_data_class=OutboundDataClass.USER_CONTENT,
                    user_authorized_external=True,
                )
            )

    with pytest.raises(Exception, match="egress policy"):
        asyncio.run(run())
    assert not called


@pytest.mark.parametrize(
    "provider_type,args",
    [
        (BraveProvider, ("secret",)),
        (SearXNGProvider, ("https://search.internal",)),
    ],
)
def test_non_native_domain_filters_are_rendered_as_query_operators(provider_type, args) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if provider_type is BochaProvider:
            query_text = json.loads(request.content)["query"]
            payload = {"data": {"webPages": {"value": []}}}
        elif provider_type is BraveProvider:
            query_text = request.url.params["q"]
            payload = {"web": {"results": []}}
        else:
            query_text = request.url.params["q"]
            payload = {"results": [{"url": "https://official.example/evidence", "title": "Evidence"}]}
        assert "site:official.example" in query_text
        assert "-site:spam.example" in query_text
        return httpx.Response(200, json=payload)

    async def run() -> None:
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            provider = provider_type(client, *args)
            await provider.search(
                SearchQuery(
                    id="Q-domain",
                    text="official evidence",
                    include_domains=["official.example"],
                    exclude_domains=["spam.example"],
                )
            )

    asyncio.run(run())


def test_bocha_domain_constraints_use_documented_natural_language_style() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        query_text = json.loads(request.content)["query"]
        assert "仅返回这些官方网站的结果：" in query_text
        assert "official.example" in query_text
        return httpx.Response(200, json={"data": {"webPages": {"value": []}}})

    async def run() -> None:
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            await BochaProvider(client, "secret").search(
                SearchQuery(
                    id="Q-domain-bocha",
                    text="官方证据",
                    include_domains=["official.example"],
                )
            )

    asyncio.run(run())


def test_provider_domain_constraints_are_enforced_after_retrieval() -> None:
    def handler(_: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"web": {"results": [
            {"url": "https://unrelated.example/noise", "title": "Noise"},
            {"url": "https://news.official.example/evidence", "title": "Evidence"},
            {"url": "https://spam.example/blocked", "title": "Blocked"},
        ]}})

    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            return await BraveProvider(client, "secret").search(
                SearchQuery(
                    id="Q-domain-enforced",
                    text="official evidence",
                    include_domains=["official.example", "spam.example"],
                    exclude_domains=["spam.example"],
                )
            )

    page = asyncio.run(run())
    assert [item.url for item in page.candidates] == [
        "https://news.official.example/evidence"
    ]
