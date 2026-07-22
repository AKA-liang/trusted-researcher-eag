"""Brave Search API adapter."""

from __future__ import annotations

from time import perf_counter

from ..contracts import SearchPage, SearchQuery, SearchVertical
from .base import (
    SearchProvider,
    candidate,
    elapsed_ms,
    raise_for_provider,
    response_json,
    query_text_with_domain_operators,
    validate_query_egress,
)


_BRAVE_SEARCH_LANGUAGES = {
    "ar", "eu", "bn", "bg", "ca", "zh-hans", "zh-hant", "hr", "cs", "da", "nl",
    "en", "en-gb", "et", "fi", "fr", "gl", "de", "el", "gu", "he", "hi", "hu",
    "is", "it", "jp", "kn", "ko", "lv", "lt", "ms", "ml", "mr", "nb", "pl",
    "pt-br", "pt-pt", "pa", "ro", "ru", "sr", "sk", "sl", "es", "sv", "ta",
    "te", "th", "tr", "uk", "vi",
}


def brave_search_language(language: str | None) -> str | None:
    """Map BCP-47-ish task languages to Brave's documented enum values."""

    if not language:
        return None
    normalized = language.strip().lower().replace("_", "-")
    aliases = {
        "zh": "zh-hans",
        "zh-cn": "zh-hans",
        "zh-sg": "zh-hans",
        "zh-hans-cn": "zh-hans",
        "zh-tw": "zh-hant",
        "zh-hk": "zh-hant",
        "zh-mo": "zh-hant",
        "zh-hant-tw": "zh-hant",
        "ja": "jp",
        "ja-jp": "jp",
        "pt": "pt-pt",
    }
    mapped = aliases.get(normalized, normalized)
    if mapped in _BRAVE_SEARCH_LANGUAGES:
        return mapped
    base = mapped.split("-", 1)[0]
    return base if base in _BRAVE_SEARCH_LANGUAGES else None


class BraveProvider(SearchProvider):
    name = "brave"
    endpoint = "https://api.search.brave.com/res/v1/web/search"
    vertical_endpoints = {
        SearchVertical.WEB: endpoint,
        SearchVertical.NEWS: "https://api.search.brave.com/res/v1/news/search",
        SearchVertical.IMAGES: "https://api.search.brave.com/res/v1/images/search",
    }

    def __init__(self, client, api_key: str) -> None:
        super().__init__(client)
        self.api_key = api_key

    async def search(self, query: SearchQuery) -> SearchPage:
        validate_query_egress(query, self.name)
        started = perf_counter()
        params: dict[str, object] = {
            "q": query_text_with_domain_operators(query),
            "count": query.count,
        }
        search_language = brave_search_language(query.language)
        if search_language:
            params["search_lang"] = search_language
        if query.country:
            params["country"] = query.country
        if query.freshness and query.vertical != SearchVertical.IMAGES:
            params["freshness"] = query.freshness
        response = await self.client.get(
            self.vertical_endpoints[query.vertical],
            headers={"X-Subscription-Token": self.api_key, "Accept": "application/json"},
            params=params,
        )
        raise_for_provider(response, self.name)
        payload = response_json(response, self.name)
        if query.vertical == SearchVertical.WEB:
            web = payload.get("web", {})
            results = web.get("results", []) if isinstance(web, dict) else []
        else:
            results = payload.get("results", [])
        candidates = []
        for index, item in enumerate(results if isinstance(results, list) else [], start=1):
            if not isinstance(item, dict):
                continue
            properties = item.get("properties") if isinstance(item.get("properties"), dict) else {}
            thumbnail = item.get("thumbnail") if isinstance(item.get("thumbnail"), dict) else {}
            normalized = candidate(
                query=query,
                provider=self.name,
                rank=index,
                url=item.get("url"),
                title=item.get("title"),
                snippet=item.get("description"),
                published_at_hint=(
                    item.get("page_fetched")
                    if query.vertical == SearchVertical.IMAGES
                    else item.get("page_age") or item.get("age")
                ),
                source_type_hint=(
                    "image_source_page"
                    if query.vertical == SearchVertical.IMAGES
                    else "news_article"
                    if query.vertical == SearchVertical.NEWS
                    else None
                ),
                provider_metadata={
                    "vertical": query.vertical.value,
                    "profile": item.get("profile"),
                    "source": item.get("source"),
                    "confidence": item.get("confidence"),
                    "original_image_url": properties.get("url"),
                    "image_width": properties.get("width"),
                    "image_height": properties.get("height"),
                    "thumbnail_url": thumbnail.get("src"),
                },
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
