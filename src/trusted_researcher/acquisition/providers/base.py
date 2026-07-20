"""Shared provider interface and response normalization helpers."""

from __future__ import annotations

from abc import ABC, abstractmethod
from time import perf_counter
from typing import Any

import httpx

from ..contracts import CandidateSource, SearchPage, SearchQuery
from ..urls import normalize_url


class ProviderError(RuntimeError):
    """Sanitized provider failure; never include credentials or response bodies."""

    def __init__(
        self,
        message: str,
        *,
        status_code: int | None = None,
        retry_after_seconds: float | None = None,
    ) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.retry_after_seconds = retry_after_seconds


class SearchProvider(ABC):
    name: str

    def __init__(self, client: httpx.AsyncClient) -> None:
        self.client = client

    @abstractmethod
    async def search(self, query: SearchQuery) -> SearchPage:
        raise NotImplementedError


def elapsed_ms(started: float) -> float:
    return max(0.0, (perf_counter() - started) * 1000)


def candidate(
    *,
    query: SearchQuery,
    provider: str,
    rank: int,
    url: Any,
    title: Any = "",
    snippet: Any = "",
    published_at_hint: Any = None,
    source_type_hint: Any = None,
    provider_metadata: dict[str, Any] | None = None,
) -> CandidateSource | None:
    if not isinstance(url, str) or not url.strip():
        return None
    try:
        normalized_url = normalize_url(url)
    except ValueError:
        return None
    return CandidateSource(
        query_id=query.id,
        provider=provider,
        provider_rank=rank,
        url=normalized_url,
        title=title if isinstance(title, str) else "",
        snippet=snippet if isinstance(snippet, str) else "",
        published_at_hint=published_at_hint if isinstance(published_at_hint, str) else None,
        source_type_hint=source_type_hint if isinstance(source_type_hint, str) else None,
        provider_metadata=provider_metadata or {},
    )


def raise_for_provider(response: httpx.Response, provider: str) -> None:
    try:
        response.raise_for_status()
    except httpx.HTTPStatusError as error:
        retry_after_seconds = None
        try:
            retry_after_seconds = float(response.headers.get("retry-after", ""))
        except ValueError:
            pass
        raise ProviderError(
            f"{provider} request failed with HTTP {response.status_code}",
            status_code=response.status_code,
            retry_after_seconds=retry_after_seconds,
        ) from error


def response_json(response: httpx.Response, provider: str) -> dict[str, Any]:
    try:
        payload = response.json()
    except ValueError as error:
        raise ProviderError(f"{provider} returned invalid JSON") from error
    if not isinstance(payload, dict):
        raise ProviderError(f"{provider} returned an unexpected JSON shape")
    return payload
