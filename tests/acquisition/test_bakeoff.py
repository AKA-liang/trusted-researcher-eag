import asyncio

import httpx

from trusted_researcher.acquisition.bakeoff import (
    BakeoffManifest,
    run_bakeoff,
    score_urls,
)
from trusted_researcher.acquisition.contracts import CandidateSource, SearchPage
from trusted_researcher.acquisition.providers.base import SearchProvider


class FakeProvider(SearchProvider):
    name = "fake"

    async def search(self, query):
        return SearchPage(
            provider=self.name,
            query=query,
            candidates=[
                CandidateSource(query_id=query.id, provider=self.name, provider_rank=1, url="https://wrong.test/"),
                CandidateSource(query_id=query.id, provider=self.name, provider_rank=2, url="https://example.com/gold?utm_source=x"),
            ],
            elapsed_ms=12.0,
        )


class FlakyProvider(FakeProvider):
    name = "flaky"

    def __init__(self):
        super().__init__(client=None)
        self.calls = 0

    async def search(self, query):
        self.calls += 1
        if self.calls < 3:
            raise httpx.ReadError("temporary disconnect")
        return await super().search(query)


def manifest() -> BakeoffManifest:
    return BakeoffManifest.model_validate(
        {
            "id": "test",
            "title": "Test",
            "frozen_at": "2026-07-17",
            "sources": [{"id": "S1", "title": "Gold", "urls": ["https://example.com/gold"]}],
            "queries": [{"id": "Q1", "text": "find gold", "gold_source_ids": ["S1"]}],
        }
    )


def test_score_urls_normalizes_identity() -> None:
    score = score_urls(
        ["https://wrong.test/", "https://example.com/gold?utm_campaign=a#x"],
        {"https://example.com/gold"},
        10,
    )
    assert score["recall"] == 1.0
    assert score["reciprocal_rank"] == 0.5


def test_run_bakeoff() -> None:
    provider = FakeProvider(client=None)
    result = asyncio.run(run_bakeoff(manifest(), {"fake": provider}))
    assert result["providers"][0]["mean_recall_at_k"] == 1.0
    assert result["providers"][0]["mean_reciprocal_rank"] == 0.5
    assert result["providers"][0]["queries"][0]["returned_urls_at_k"]


def test_transient_transport_errors_are_retried() -> None:
    provider = FlakyProvider()
    result = asyncio.run(run_bakeoff(manifest(), {"flaky": provider}))
    assert provider.calls == 3
    assert result["providers"][0]["successful_query_count"] == 1
