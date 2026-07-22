"""Exa Search API adapter."""

from __future__ import annotations

from time import perf_counter

from ..contracts import SearchPage, SearchQuery
from .base import (
    SearchProvider,
    candidate,
    elapsed_ms,
    raise_for_provider,
    response_json,
    validate_query_egress,
)


class ExaProvider(SearchProvider):
    name = "exa"
    endpoint = "https://api.exa.ai/search"

    def __init__(self, client, api_key: str) -> None:
        super().__init__(client)
        self.api_key = api_key

    async def search(self, query: SearchQuery) -> SearchPage:
        validate_query_egress(query, self.name)
        started = perf_counter()
        body: dict[str, object] = {
            "query": query.text,
            "numResults": query.count,
            "contents": {"text": {"maxCharacters": 500}},
        }
        if query.include_domains:
            body["includeDomains"] = query.include_domains
        if query.exclude_domains:
            body["excludeDomains"] = query.exclude_domains
        response = await self.client.post(
            self.endpoint,
            headers={"x-api-key": self.api_key, "Accept": "application/json"},
            json=body,
        )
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
                snippet=item.get("text") or item.get("summary"),
                published_at_hint=item.get("publishedDate"),
                provider_metadata={"id": item.get("id"), "author": item.get("author")},
            )
            if normalized:
                candidates.append(normalized)
        return SearchPage(
            provider=self.name,
            query=query,
            candidates=candidates,
            request_id=str(payload.get("requestId")) if payload.get("requestId") else None,
            elapsed_ms=elapsed_ms(started),
        )
