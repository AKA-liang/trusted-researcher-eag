import json

import httpx
import pytest

from trusted_researcher.acquisition.hacker_news import (
    fetch_hacker_news_thread,
    hacker_news_item_id,
)


def test_hacker_news_item_id_is_strict() -> None:
    assert hacker_news_item_id("https://news.ycombinator.com/item?id=123") == 123
    assert hacker_news_item_id("https://example.com/item?id=123") is None
    assert hacker_news_item_id("https://news.ycombinator.com/news?id=123") is None


@pytest.mark.asyncio
async def test_hacker_news_connector_preserves_raw_items_and_builds_replayable_text() -> None:
    payloads = {
        "/v0/item/100.json": {
            "id": 100,
            "type": "story",
            "by": "alice",
            "title": "Privacy boundary",
            "kids": [102, 101],
        },
        "/v0/item/101.json": {
            "id": 101,
            "type": "comment",
            "by": "bob",
            "text": "Retention <b>exception</b>",
        },
        "/v0/item/102.json": {
            "id": 102,
            "type": "comment",
            "by": "carol",
            "text": "Counter evidence",
        },
    }

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/robots.txt":
            return httpx.Response(200, text="User-agent: *\nAllow: /\n")
        return httpx.Response(200, json=payloads[request.url.path])

    async def resolver(host, port, policy):
        assert host == "hacker-news.firebaseio.com"
        return ("203.0.113.10",)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        result = await fetch_hacker_news_thread(
            "https://news.ycombinator.com/item?id=100",
            client=client,
            resolver=resolver,
        )

    assert result.item_count == 3
    assert result.comment_count == 2
    assert b"Retention exception" in result.markdown
    assert b"Comment 101" in result.markdown
    raw = json.loads(result.raw_json)
    assert raw["connector"] == "hacker-news-firebase"
    assert [item["id"] for item in raw["items"]] == [100, 101, 102]
