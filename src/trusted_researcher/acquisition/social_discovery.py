"""Official/public social search adapters and auditable coverage-balanced sampling."""

from __future__ import annotations

from collections import Counter, defaultdict
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
import os
from typing import Any
from urllib.parse import urlsplit

import httpx
from lxml import html

from .contracts import CandidateSource, SearchPage, SearchQuery
from .providers.base import ProviderError, SearchProvider, candidate, elapsed_ms, validate_query_egress
from time import perf_counter


def _provider_error(response: httpx.Response, provider: str) -> ProviderError:
    code = "rate_limited" if response.status_code == 429 else "authentication_failed" if response.status_code in {401, 403} else "provider_http_error"
    return ProviderError(f"{provider} HTTP {response.status_code}", code=code, status_code=response.status_code)


def _plain_html(value: str) -> str:
    try:
        return " ".join(html.fromstring(f"<div>{value}</div>").text_content().split())
    except (ValueError, TypeError):
        return " ".join(str(value).split())


class XRecentSearchProvider(SearchProvider):
    """X official recent-search API (the platform-defined recent window)."""

    name = "x_recent"

    def __init__(self, client: httpx.AsyncClient, bearer_token: str, *, endpoint: str = "https://api.x.com/2/tweets/search/recent") -> None:
        super().__init__(client)
        self.bearer_token = bearer_token
        self.endpoint = endpoint

    async def search(self, query: SearchQuery) -> SearchPage:
        validate_query_egress(query, self.name)
        started = perf_counter()
        response = await self.client.get(
            self.endpoint,
            headers={"Authorization": f"Bearer {self.bearer_token}"},
            params={
                "query": query.text,
                "max_results": max(10, min(100, query.count)),
                "tweet.fields": "author_id,created_at,lang,public_metrics,conversation_id",
                "expansions": "author_id",
                "user.fields": "username,name,verified,public_metrics",
            },
            timeout=30,
        )
        if response.status_code >= 400:
            raise _provider_error(response, self.name)
        try:
            payload = response.json()
        except ValueError as error:
            raise ProviderError("X returned invalid JSON", code="invalid_json") from error
        users = {
            user.get("id"): user
            for user in (payload.get("includes") or {}).get("users") or []
            if isinstance(user, dict)
        }
        candidates: list[CandidateSource] = []
        for index, post in enumerate(payload.get("data") or [], start=1):
            if not isinstance(post, dict):
                continue
            author = users.get(post.get("author_id"), {})
            username = author.get("username") or post.get("author_id") or "i"
            normalized = candidate(
                query=query,
                provider=self.name,
                rank=index,
                url=f"https://x.com/{username}/status/{post.get('id')}",
                title=f"X post by @{username}",
                snippet=post.get("text", ""),
                published_at_hint=post.get("created_at"),
                source_type_hint="social_post",
                provider_metadata={
                    "platform": "x",
                    "post_id": post.get("id"),
                    "author_id": post.get("author_id"),
                    "author_handle": username,
                    "language": post.get("lang"),
                    "conversation_id": post.get("conversation_id"),
                    "public_metrics": post.get("public_metrics") or {},
                    "verified_author": bool(author.get("verified")),
                },
            )
            if normalized:
                candidates.append(normalized)
        return SearchPage(
            provider=self.name,
            query=query,
            candidates=candidates,
            request_id=(payload.get("meta") or {}).get("newest_id"),
            elapsed_ms=elapsed_ms(started),
            diagnostics={
                "api_scope": "recent_search",
                "result_count": (payload.get("meta") or {}).get("result_count", len(candidates)),
                "next_token_present": bool((payload.get("meta") or {}).get("next_token")),
            },
        )


class BlueskySearchProvider(SearchProvider):
    name = "bluesky_public"

    def __init__(self, client: httpx.AsyncClient, *, endpoint: str = "https://public.api.bsky.app/xrpc/app.bsky.feed.searchPosts") -> None:
        super().__init__(client)
        self.endpoint = endpoint

    async def search(self, query: SearchQuery) -> SearchPage:
        validate_query_egress(query, self.name)
        started = perf_counter()
        response = await self.client.get(
            self.endpoint,
            params={"q": query.text, "limit": min(100, query.count), "sort": "latest"},
            timeout=30,
        )
        if response.status_code >= 400:
            raise _provider_error(response, self.name)
        try:
            payload = response.json()
        except ValueError as error:
            raise ProviderError("Bluesky returned invalid JSON", code="invalid_json") from error
        candidates: list[CandidateSource] = []
        for index, view in enumerate(payload.get("posts") or [], start=1):
            if not isinstance(view, dict):
                continue
            uri = str(view.get("uri", ""))
            rkey = uri.rsplit("/", 1)[-1]
            author = view.get("author") or {}
            handle = author.get("handle") or author.get("did") or "unknown"
            record = view.get("record") or {}
            normalized = candidate(
                query=query,
                provider=self.name,
                rank=index,
                url=f"https://bsky.app/profile/{handle}/post/{rkey}",
                title=f"Bluesky post by @{handle}",
                snippet=record.get("text", ""),
                published_at_hint=record.get("createdAt") or view.get("indexedAt"),
                source_type_hint="social_post",
                provider_metadata={
                    "platform": "bluesky",
                    "at_uri": uri,
                    "cid": view.get("cid"),
                    "author_id": author.get("did"),
                    "author_handle": handle,
                    "indexed_at": view.get("indexedAt"),
                    "public_metrics": {
                        "likes": view.get("likeCount", 0),
                        "replies": view.get("replyCount", 0),
                        "reposts": view.get("repostCount", 0),
                        "quotes": view.get("quoteCount", 0),
                    },
                },
            )
            if normalized:
                candidates.append(normalized)
        return SearchPage(
            provider=self.name,
            query=query,
            candidates=candidates,
            request_id=None,
            elapsed_ms=elapsed_ms(started),
            diagnostics={"cursor_present": bool(payload.get("cursor")), "api_scope": "public_appview_search"},
        )


class MastodonSearchProvider(SearchProvider):
    name = "mastodon_status_search"

    def __init__(self, client: httpx.AsyncClient, base_url: str, token: str) -> None:
        super().__init__(client)
        self.endpoint = f"{base_url.rstrip('/')}/api/v2/search"
        self.token = token

    async def search(self, query: SearchQuery) -> SearchPage:
        validate_query_egress(query, self.name)
        started = perf_counter()
        response = await self.client.get(
            self.endpoint,
            headers={"Authorization": f"Bearer {self.token}"},
            params={"q": query.text, "type": "statuses", "limit": min(40, query.count)},
            timeout=30,
        )
        if response.status_code >= 400:
            raise _provider_error(response, self.name)
        try:
            payload = response.json()
        except ValueError as error:
            raise ProviderError("Mastodon returned invalid JSON", code="invalid_json") from error
        candidates: list[CandidateSource] = []
        for index, status in enumerate(payload.get("statuses") or [], start=1):
            account = status.get("account") or {}
            normalized = candidate(
                query=query,
                provider=self.name,
                rank=index,
                url=status.get("url") or status.get("uri"),
                title=f"Mastodon post by @{account.get('acct', 'unknown')}",
                snippet=_plain_html(status.get("content", "")),
                published_at_hint=status.get("created_at"),
                source_type_hint="social_post",
                provider_metadata={
                    "platform": "mastodon",
                    "post_id": status.get("id"),
                    "author_id": account.get("id"),
                    "author_handle": account.get("acct"),
                    "language": status.get("language"),
                    "public_metrics": {
                        "replies": status.get("replies_count", 0),
                        "reposts": status.get("reblogs_count", 0),
                        "likes": status.get("favourites_count", 0),
                    },
                },
            )
            if normalized:
                candidates.append(normalized)
        return SearchPage(
            provider=self.name,
            query=query,
            candidates=candidates,
            elapsed_ms=elapsed_ms(started),
            diagnostics={"instance": urlsplit(self.endpoint).hostname, "authenticated_full_text": True},
        )


class DomainSocialSearchProvider(SearchProvider):
    """Run a normal search provider with an auditable platform site constraint."""

    def __init__(
        self,
        provider: SearchProvider,
        domain: str,
        platform: str,
        *,
        provider_name: str | None = None,
    ) -> None:
        # Test doubles and local adapters may implement only ``search``.
        super().__init__(getattr(provider, "client", None))
        self.provider = provider
        self.domain = domain
        self.platform = platform
        self.name = f"{provider_name or getattr(provider, 'name', type(provider).__name__.lower())}_{platform}"

    async def search(self, query: SearchQuery) -> SearchPage:
        constrained = query.model_copy(
            update={"include_domains": sorted({*query.include_domains, self.domain})}
        )
        page = await self.provider.search(constrained)
        domain_candidates = [
            item
            for item in page.candidates
            if (
                (urlsplit(item.url).hostname or "").casefold() == self.domain
                or (urlsplit(item.url).hostname or "").casefold().endswith(f".{self.domain}")
            )
        ]
        candidates = [
            item.model_copy(
                update={
                    "provider": self.name,
                    "provider_metadata": {
                        **item.provider_metadata,
                        "platform": self.platform,
                        "sampling_route": "site_constrained_web_search",
                    },
                }
            )
            for item in domain_candidates
        ]
        return page.model_copy(
            update={
                "provider": self.name,
                "query": query,
                "candidates": candidates,
                "diagnostics": {
                    **page.diagnostics,
                    "site_constraint": self.domain,
                    "platform": self.platform,
                    "upstream_candidate_count": len(page.candidates),
                    "accepted_domain_candidate_count": len(candidates),
                    "off_domain_candidate_count": len(page.candidates) - len(candidates),
                },
            }
        )


def configured_social_providers(
    client: httpx.AsyncClient,
    *,
    general_providers: dict[str, SearchProvider] | None = None,
    environ: dict[str, str] | None = None,
) -> tuple[dict[str, SearchProvider], dict[str, str]]:
    values = os.environ if environ is None else environ
    providers: dict[str, SearchProvider] = {"bluesky_public": BlueskySearchProvider(client)}
    unavailable: dict[str, str] = {}
    if values.get("X_BEARER_TOKEN"):
        providers["x_recent"] = XRecentSearchProvider(client, values["X_BEARER_TOKEN"])
    else:
        unavailable["x_recent"] = "X_BEARER_TOKEN_not_configured"
    if values.get("MASTODON_ACCESS_TOKEN"):
        providers["mastodon_status_search"] = MastodonSearchProvider(
            client,
            values.get("MASTODON_BASE_URL", "https://mastodon.social"),
            values["MASTODON_ACCESS_TOKEN"],
        )
    else:
        unavailable["mastodon_status_search"] = "MASTODON_ACCESS_TOKEN_not_configured"
    general_providers = general_providers or {}
    constrained_provider_count = 0
    for provider_name in ("searxng", "brave", "exa", "bocha"):
        provider = general_providers.get(provider_name)
        if provider is not None:
            for domain, platform in (
                ("mp.weixin.qq.com", "wechat_public_account"),
                ("x.com", "x"),
            ):
                wrapper = DomainSocialSearchProvider(
                    provider,
                    domain,
                    platform,
                    provider_name=provider_name,
                )
                providers[wrapper.name] = wrapper
                constrained_provider_count += 1
    if constrained_provider_count == 0:
        unavailable["wechat_public_account"] = "no_general_search_provider_available"
    return providers, unavailable


def _parse_time(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed.astimezone(UTC) if parsed.tzinfo else parsed.replace(tzinfo=UTC)


def _time_bucket(value: str | None, now: datetime) -> str:
    parsed = _parse_time(value)
    if parsed is None:
        return "unknown"
    age = now - parsed
    if age <= timedelta(days=7):
        return "last_7_days"
    if age <= timedelta(days=30):
        return "last_30_days"
    if age <= timedelta(days=365):
        return "last_year"
    return "older"


@dataclass(frozen=True, slots=True)
class SocialSample:
    selected: tuple[CandidateSource, ...]
    diagnostics: dict[str, Any]


def coverage_balanced_sample(
    candidates: list[CandidateSource],
    *,
    limit: int = 30,
    max_per_author: int = 2,
    now: datetime | None = None,
) -> SocialSample:
    """Balance platforms, authors, and time buckets; never claim statistical representativeness."""

    now = now or datetime.now(UTC)
    groups: dict[str, list[CandidateSource]] = defaultdict(list)
    for item in candidates:
        platform = str(item.provider_metadata.get("platform") or item.provider)
        groups[platform].append(item)
    for items in groups.values():
        items.sort(key=lambda item: (_parse_time(item.published_at_hint) or datetime.min.replace(tzinfo=UTC), -item.provider_rank), reverse=True)
    author_counts: Counter[str] = Counter()
    selected: list[CandidateSource] = []
    platforms = sorted(groups)
    while len(selected) < limit and platforms:
        progress = False
        for platform in list(platforms):
            items = groups[platform]
            picked = None
            for index, item in enumerate(items):
                author = str(item.provider_metadata.get("author_id") or item.provider_metadata.get("author_handle") or item.url)
                if author_counts[author] < max_per_author:
                    picked = items.pop(index)
                    author_counts[author] += 1
                    break
            if picked is not None:
                selected.append(picked)
                progress = True
                if len(selected) >= limit:
                    break
            if not items:
                platforms.remove(platform)
        if not progress:
            break
    bucket_counts = Counter(_time_bucket(item.published_at_hint, now) for item in selected)
    platform_counts = Counter(str(item.provider_metadata.get("platform") or item.provider) for item in selected)
    status = "coverage_balanced" if len(platform_counts) >= 2 and len(author_counts) >= 3 else "insufficient_coverage"
    return SocialSample(
        tuple(selected),
        {
            "sampling_method": "deterministic_round_robin_platform_author_time_audit",
            "representativeness_claim": "none",
            "coverage_status": status,
            "candidate_count": len(candidates),
            "selected_count": len(selected),
            "platform_counts": dict(platform_counts),
            "time_bucket_counts": dict(bucket_counts),
            "distinct_author_count": len(author_counts),
            "max_per_author": max_per_author,
        },
    )
