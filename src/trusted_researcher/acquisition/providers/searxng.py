"""SearXNG JSON API adapter for development and controlled fallback."""

from __future__ import annotations

import re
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

    @staticmethod
    def _simplified_text(text: str) -> str:
        """Remove planner boilerplate while preserving the first useful search terms."""

        boilerplate = {
            "latest",
            "current",
            "update",
            "as",
            "of",
            "截至",
            "当前",
            "最新",
            "更新",
        }
        useful: list[str] = []
        seen: set[str] = set()
        for raw in re.findall(r'"[^"]+"|[^\s()]+', text):
            token = raw.strip('"').strip()
            folded = token.casefold()
            if (
                not token
                or folded in boilerplate
                or re.fullmatch(r"20\d{2}-\d{2}-\d{2}", token)
                or folded in seen
            ):
                continue
            useful.append(token)
            seen.add(folded)
        return " ".join(useful[:6])

    @staticmethod
    def _identifier_tokens(text: str) -> list[str]:
        """Extract stable public identifiers usable for narrow domain lookup."""

        identifiers: list[str] = []
        for token in re.findall(r"(?<!\w)[A-Za-z0-9.^:-]{4,}(?!\w)", text):
            if not any(character.isdigit() for character in token):
                continue
            digit_core = "".join(character for character in token if character.isdigit())
            for value in (digit_core if len(digit_core) >= 4 else None, token):
                if value and value not in identifiers:
                    identifiers.append(value)
        return identifiers[:3]

    @classmethod
    def _query_terms(cls, text: str) -> list[str]:
        generic = {
            "latest",
            "current",
            "update",
            "as",
            "of",
            "截至",
            "当前",
            "最新",
            "更新",
            "历史",
            "数据",
            "分析",
            "报告",
            "消息",
            "问题",
        }
        terms: list[str] = []
        for token in re.findall(r'"[^"]+"|[^\s()]+', text):
            value = token.strip('"').strip().casefold()
            if (
                len(value) < 2
                or value in generic
                or re.fullmatch(r"20\d{2}(?:-\d{2}-\d{2})?", value)
                or value in terms
            ):
                continue
            terms.append(value)
        return terms

    @classmethod
    def _relevance_score(cls, query_text: str, item: dict[str, object]) -> int:
        title = str(item.get("title") or "").casefold()
        content = str(item.get("content") or "").casefold()
        url = str(item.get("url") or "").casefold()
        return sum(
            2 * int(term in title) + int(term in content) + int(term in url)
            for term in cls._query_terms(query_text)
        )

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
        stable_engines = {
            SearchVertical.WEB: (
                "naver,360search,bing"
                if query.language.casefold().startswith(("zh", "ko"))
                else "bing,naver"
            ),
            SearchVertical.NEWS: "bing news,duckduckgo news,naver news",
            SearchVertical.IMAGES: "bing images,duckduckgo images",
        }[query.vertical]
        fallback_params = {
            **{key: value for key, value in params.items() if key != "categories"},
            "engines": stable_engines,
        }
        simplified_text = self._simplified_text(query.text)
        simplified_queries: list[str] = []
        if simplified_text and simplified_text != query.text.strip():
            if query.include_domains:
                simplified_queries.extend(
                    f"{simplified_text} site:{domain}" for domain in query.include_domains[:4]
                )
            else:
                simplified_queries.append(simplified_text)
        attempts = [params, fallback_params]
        identifiers = self._identifier_tokens(query.text)
        if query.include_domains and identifiers:
            for domain in query.include_domains[:4]:
                localized_engines = (
                    "naver"
                    if domain.endswith((".kr", "krx.co.kr", "naver.com"))
                    else stable_engines
                )
                attempts.append(
                    {
                        **fallback_params,
                        "q": f"{identifiers[0]} site:{domain}",
                        "language": "all",
                        "engines": localized_engines,
                    }
                )
        attempts.extend({**fallback_params, "q": text} for text in simplified_queries)
        first_unresponsive: list[object] = []
        final_unresponsive: list[object] = []
        candidates = []
        attempted_queries: list[str] = []
        attempted_engines: list[str] = []
        for attempt_index, attempt_params in enumerate(attempts):
            attempted_queries.append(str(attempt_params["q"]))
            attempted_engines.append(str(attempt_params.get("engines", "default")))
            response = await self.client.get(self.endpoint, params=attempt_params)
            raise_for_provider(response, self.name)
            payload = response_json(response, self.name)
            unresponsive = payload.get("unresponsive_engines", [])
            if attempt_index == 0:
                first_unresponsive = unresponsive
            final_unresponsive = unresponsive
            results = payload.get("results", [])
            attempt_candidates: list[tuple[int, object]] = []
            for index, item in enumerate(
                results if isinstance(results, list) else [], start=1
            ):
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
                    provider_metadata={
                        "engine": item.get("engine"),
                        "engines": item.get("engines"),
                        "query_fallback_stage": attempt_index,
                        "lexical_relevance_score": self._relevance_score(
                            query.text, item
                        ),
                    },
                )
                if normalized:
                    attempt_candidates.append(
                        (self._relevance_score(query.text, item), normalized)
                    )
            relevant_candidates = [
                pair for pair in attempt_candidates if pair[0] > 0
            ]
            if relevant_candidates:
                candidates = [
                    item
                    for _, item in sorted(
                        relevant_candidates,
                        key=lambda pair: (-pair[0], pair[1].provider_rank),
                    )
                ]
                break
            if attempt_candidates and query.include_domains:
                candidates = [
                    item
                    for _, item in sorted(
                        attempt_candidates,
                        key=lambda pair: (-pair[0], pair[1].provider_rank),
                    )
                ]
                break
        fallback_used = len(attempted_queries) > 1
        if not candidates:
            raise ProviderError(
                "SearXNG completed but both the default and stable fallback engine routes returned no candidates",
                code="zero_candidates",
                diagnostics={
                    "fallback_used": fallback_used,
                    "first_unresponsive_engines": first_unresponsive,
                    "final_unresponsive_engines": final_unresponsive,
                    "vertical": query.vertical.value,
                    "attempted_query_count": len(attempted_queries),
                    "attempted_engines": attempted_engines,
                    "simplified_query_used": bool(simplified_queries),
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
                "final_unresponsive_engines": final_unresponsive,
                "attempted_query_count": len(attempted_queries),
                "attempted_engines": attempted_engines,
                "simplified_query_used": len(attempted_queries) > 2,
            },
        )
