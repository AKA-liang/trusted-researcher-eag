import asyncio
import json

import httpx
import pytest

from trusted_researcher.acquisition.contracts import SearchQuery
from trusted_researcher.acquisition.providers.bocha import BochaProvider
from trusted_researcher.acquisition.providers.brave import BraveProvider
from trusted_researcher.acquisition.providers.exa import ExaProvider
from trusted_researcher.acquisition.providers.searxng import SearXNGProvider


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


@pytest.mark.parametrize("provider_type,args", [(BochaProvider, ("secret",)), (BraveProvider, ("secret",))])
def test_provider_errors_do_not_echo_response_body(provider_type, args) -> None:
    def handler(_: httpx.Request) -> httpx.Response:
        return httpx.Response(401, text="body-containing-secret")

    with pytest.raises(Exception) as captured:
        run_provider(provider_type, handler, *args)
    assert "body-containing-secret" not in str(captured.value)
