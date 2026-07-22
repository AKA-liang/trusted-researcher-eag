"""SearXNG JSON API adapter for development and controlled fallback."""

from __future__ import annotations

from time import perf_counter

from ..contracts import SearchPage, SearchQuery, SearchVertical
from .base import (
    ProviderError,
    SearchProvider,
    candidate,
    elapsed_ms,
    raise_for_provider,
    response_json,
    query_text_with_domain_operators,
    validate_query_egress,
)


class SearXNGProvider(SearchProvider):
    name = "searxng"

    def __init__(self, client, base_url: str) -> None:
        super().__init__(client)
        self.endpoint = f"{base_url.rstrip('/')}/search"

    async def search(self, query: SearchQuery) -> SearchPage:
        validate_query_egress(query, self.name)
        started = perf_counter()
        params: dict[str, object] = {
            "q": query_text_with_domain_operators(query),
            "format": "json",
            "language": query.language,
            "pageno": 1,
            "categories": {
                SearchVertical.WEB: "general",
                SearchVertical.NEWS: "news",
                SearchVertical.IMAGES: "images",
            }[query.vertical],
        }
        if query.freshness:
            params["time_range"] = query.freshness
        response = await self.client.get(self.endpoint, params=params)
        raise_for_provider(response, self.name)
        payload = response_json(response, self.name)
        first_unresponsive = payload.get("unresponsive_engines", [])
        fallback_used = False
        if not payload.get("results"):
            fallback_used = True
            fallback_params = {
                **{key: value for key, value in params.items() if key != "categories"},
                "engines": {
                    SearchVertical.WEB: (
                        "360search,bing"
                        if query.language.casefold().startswith("zh")
                        else "bing"
                    ),
                    SearchVertical.NEWS: "duckduckgo news,wikinews",
                    SearchVertical.IMAGES: "bing images,duckduckgo images",
                }[query.vertical],
            }
            response = await self.client.get(self.endpoint, params=fallback_params)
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
        if not candidates:
            raise ProviderError(
                "SearXNG completed but both the default and stable fallback engine routes returned no candidates",
                code="zero_candidates",
                diagnostics={
                    "fallback_used": fallback_used,
                    "first_unresponsive_engines": first_unresponsive,
                    "final_unresponsive_engines": payload.get("unresponsive_engines", []),
                    "vertical": query.vertical.value,
                },
            )
        return SearchPage(
            provider=self.name,
            query=query,
            candidates=candidates,
            request_id=None,
            elapsed_ms=elapsed_ms(started),
            diagnostics={
                "fallback_used": fallback_used,
                "first_unresponsive_engines": first_unresponsive,
                "final_unresponsive_engines": payload.get("unresponsive_engines", []),
                "suggestions": payload.get("suggestions", []),
            },
        )
