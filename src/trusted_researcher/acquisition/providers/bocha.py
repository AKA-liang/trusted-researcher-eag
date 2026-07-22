"""Bocha Web Search adapter."""

from __future__ import annotations

from time import perf_counter

from ..contracts import SearchPage, SearchQuery
from .base import (
    SearchProvider,
    bocha_natural_language_query,
    candidate,
    elapsed_ms,
    raise_for_provider,
    response_json,
    validate_query_egress,
)


class BochaProvider(SearchProvider):
    name = "bocha"
    endpoint = "https://api.bochaai.com/v1/web-search"

    def __init__(self, client, api_key: str) -> None:
        super().__init__(client)
        self.api_key = api_key

    async def search(self, query: SearchQuery) -> SearchPage:
        validate_query_egress(query, self.name)
        started = perf_counter()
        body: dict[str, object] = {
            "query": bocha_natural_language_query(query),
            "count": query.count,
            "summary": False,
        }
        if query.freshness:
            body["freshness"] = query.freshness
        response = await self.client.post(
            self.endpoint,
            headers={"Authorization": f"Bearer {self.api_key}"},
            json=body,
        )
        raise_for_provider(response, self.name)
        payload = response_json(response, self.name)
        web_pages = payload.get("data", {}).get("webPages", {}) if isinstance(payload.get("data"), dict) else {}
        results = web_pages.get("value", []) if isinstance(web_pages, dict) else []
        candidates = []
        for index, item in enumerate(results if isinstance(results, list) else [], start=1):
            if not isinstance(item, dict):
                continue
            normalized = candidate(
                query=query,
                provider=self.name,
                rank=index,
                url=item.get("url"),
                title=item.get("name"),
                snippet=item.get("snippet") or item.get("summary"),
                published_at_hint=item.get("datePublished"),
                provider_metadata={"site_name": item.get("siteName")},
            )
            if normalized:
                candidates.append(normalized)
        return SearchPage(
            provider=self.name,
            query=query,
            candidates=candidates,
            request_id=str(payload.get("log_id")) if payload.get("log_id") else None,
            elapsed_ms=elapsed_ms(started),
        )
