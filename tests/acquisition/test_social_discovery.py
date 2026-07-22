from datetime import UTC, datetime, timedelta

import httpx
import pytest

from trusted_researcher.acquisition.contracts import CandidateSource, SearchQuery
from trusted_researcher.acquisition.social_discovery import (
    BlueskySearchProvider,
    DomainSocialSearchProvider,
    XRecentSearchProvider,
    configured_social_providers,
    coverage_balanced_sample,
)


@pytest.mark.asyncio
async def test_x_recent_official_api_normalizes_authors_and_metrics() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.headers["Authorization"] == "Bearer token"
        assert request.url.path == "/2/tweets/search/recent"
        return httpx.Response(
            200,
            json={
                "data": [
                    {
                        "id": "123",
                        "text": "Latest milestone",
                        "author_id": "u1",
                        "created_at": "2026-07-20T10:00:00Z",
                        "lang": "en",
                        "public_metrics": {"like_count": 5},
                    }
                ],
                "includes": {"users": [{"id": "u1", "username": "alice", "verified": True}]},
                "meta": {"result_count": 1, "newest_id": "123"},
            },
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        page = await XRecentSearchProvider(client, "token", endpoint="https://api.x.test/2/tweets/search/recent").search(
            SearchQuery(id="Q1", text="milestone", count=10)
        )
    assert page.candidates[0].url == "https://x.com/alice/status/123"
    assert page.candidates[0].provider_metadata["verified_author"] is True
    assert page.diagnostics["api_scope"] == "recent_search"


@pytest.mark.asyncio
async def test_bluesky_public_appview_search_needs_no_token() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert "Authorization" not in request.headers
        return httpx.Response(
            200,
            json={
                "posts": [
                    {
                        "uri": "at://did:plc:abc/app.bsky.feed.post/rkey",
                        "cid": "cid",
                        "author": {"did": "did:plc:abc", "handle": "alice.test"},
                        "record": {"text": "Research note", "createdAt": "2026-07-19T00:00:00Z"},
                        "likeCount": 3,
                    }
                ]
            },
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        page = await BlueskySearchProvider(client, endpoint="https://bsky.test/search").search(
            SearchQuery(id="Q1", text="research")
        )
    assert page.candidates[0].url == "https://bsky.app/profile/alice.test/post/rkey"
    assert page.candidates[0].provider_metadata["platform"] == "bluesky"


@pytest.mark.asyncio
async def test_site_constrained_provider_preserves_platform_diagnostics() -> None:
    class FakeProvider:
        name = "fake"
        client = None

        async def search(self, query):
            assert query.include_domains == ["mp.weixin.qq.com"]
            from trusted_researcher.acquisition.contracts import SearchPage

            return SearchPage(
                provider="fake",
                query=query,
                candidates=[
                    CandidateSource(query_id=query.id, provider="fake", provider_rank=1, url="https://mp.weixin.qq.com/s?id=1"),
                    CandidateSource(query_id=query.id, provider="fake", provider_rank=2, url="https://news.example.com/adjacent"),
                ],
                elapsed_ms=1,
            )

    page = await DomainSocialSearchProvider(FakeProvider(), "mp.weixin.qq.com", "wechat_public_account").search(
        SearchQuery(id="Q1", text="annual report")
    )
    assert page.provider == "fake_wechat_public_account"
    assert len(page.candidates) == 1
    assert page.candidates[0].provider_metadata["platform"] == "wechat_public_account"
    assert page.diagnostics["off_domain_candidate_count"] == 1


def test_social_sampling_balances_platforms_authors_and_audits_time() -> None:
    now = datetime(2026, 7, 21, tzinfo=UTC)
    rows = []
    for index, (platform, author, days) in enumerate(
        [("x", "a", 1), ("x", "a", 2), ("x", "a", 3), ("bluesky", "b", 10), ("mastodon", "c", 400)]
    ):
        rows.append(
            CandidateSource(
                query_id="Q1",
                provider=platform,
                provider_rank=index + 1,
                url=f"https://example.com/{index}",
                published_at_hint=(now - timedelta(days=days)).isoformat(),
                provider_metadata={"platform": platform, "author_id": author},
            )
        )
    sample = coverage_balanced_sample(rows, limit=5, max_per_author=2, now=now)
    assert len(sample.selected) == 4
    assert sample.diagnostics["representativeness_claim"] == "none"
    assert sample.diagnostics["coverage_status"] == "coverage_balanced"
    assert sample.diagnostics["time_bucket_counts"] == {
        "last_7_days": 2,
        "last_30_days": 1,
        "older": 1,
    }


def test_social_site_fallbacks_are_built_for_every_configured_general_provider() -> None:
    class General:
        def __init__(self, name):
            self.name = name
            self.client = None

    providers, unavailable = configured_social_providers(
        object(),
        general_providers={"searxng": General("searxng"), "brave": General("brave")},
        environ={},
    )
    assert {
        "searxng_wechat_public_account",
        "searxng_x",
        "brave_wechat_public_account",
        "brave_x",
    } <= set(providers)
    assert "wechat_public_account" not in unavailable
