"""Brave Search API adapter."""

from __future__ import annotations

from time import perf_counter

from ..contracts import SearchPage, SearchQuery
from .base import SearchProvider, candidate, elapsed_ms, raise_for_provider, response_json


class BraveProvider(SearchProvider):
    name = "brave"
    endpoint = "https://api.search.brave.com/res/v1/web/search"

    def __init__(self, client, api_key: str) -> None:
        super().__init__(client)
        self.api_key = api_key

    async def search(self, query: SearchQuery) -> SearchPage:
        started = perf_counter()
        params: dict[str, object] = {"q": query.text, "count": query.count}
        if query.language:
            params["search_lang"] = query.language.split("-")[0]
        if query.country:
            params["country"] = query.country
        if query.freshness:
            params["freshness"] = query.freshness
        response = await self.client.get(
            self.endpoint,
            headers={"X-Subscription-Token": self.api_key, "Accept": "application/json"},
            params=params,
        )
        raise_for_provider(response, self.name)
        payload = response_json(response, self.name)
        web = payload.get("web", {})
        results = web.get("results", []) if isinstance(web, dict) else []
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
                snippet=item.get("description"),
                published_at_hint=item.get("page_age") or item.get("age"),
                provider_metadata={"profile": item.get("profile")},
            )
            if normalized:
                candidates.append(normalized)
        request_id = response.headers.get("x-request-id")
        return SearchPage(
            provider=self.name,
            query=query,
            candidates=candidates,
            request_id=request_id,
            elapsed_ms=elapsed_ms(started),
        )
