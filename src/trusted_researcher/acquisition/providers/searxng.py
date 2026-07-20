"""SearXNG JSON API adapter for development and controlled fallback."""

from __future__ import annotations

from time import perf_counter

from ..contracts import SearchPage, SearchQuery
from .base import SearchProvider, candidate, elapsed_ms, raise_for_provider, response_json


class SearXNGProvider(SearchProvider):
    name = "searxng"

    def __init__(self, client, base_url: str) -> None:
        super().__init__(client)
        self.endpoint = f"{base_url.rstrip('/')}/search"

    async def search(self, query: SearchQuery) -> SearchPage:
        started = perf_counter()
        params: dict[str, object] = {
            "q": query.text,
            "format": "json",
            "language": query.language,
            "pageno": 1,
        }
        if query.freshness:
            params["time_range"] = query.freshness
        response = await self.client.get(self.endpoint, params=params)
        raise_for_provider(response, self.name)
        payload = response_json(response, self.name)
        results = payload.get("results", [])
        candidates = []
        for index, item in enumerate(results if isinstance(results, list) else [], start=1):
            if not isinstance(item, dict):
                continue
            normalized = candidate(
                query=query,
                provider=self.name,
                rank=index,
                url=item.get("url"),
                title=item.get("title"),
                snippet=item.get("content"),
                published_at_hint=item.get("publishedDate"),
                provider_metadata={"engine": item.get("engine"), "engines": item.get("engines")},
            )
            if normalized:
                candidates.append(normalized)
        return SearchPage(
            provider=self.name,
            query=query,
            candidates=candidates,
            request_id=None,
            elapsed_ms=elapsed_ms(started),
        )
