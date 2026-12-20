"""Shared provider interface and response normalization helpers."""

from __future__ import annotations

from abc import ABC, abstractmethod
import re
from time import perf_counter
from typing import Any
from urllib.parse import urlsplit

import httpx

from ..contracts import CandidateSource, SearchPage, SearchQuery
from ..urls import normalize_url
from ...governance import EgressRequest, EgressTrust, decide_egress


class ProviderError(RuntimeError):
    """Sanitized provider failure; never include credentials or response bodies."""

    def __init__(
        self,
        message: str,
        *,
        code: str = "provider_error",
        status_code: int | None = None,
        retry_after_seconds: float | None = None,
        diagnostics: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.status_code = status_code
        self.retry_after_seconds = retry_after_seconds
        self.diagnostics = diagnostics or {}


class SearchProvider(ABC):
    name: str

    def __init__(self, client: httpx.AsyncClient) -> None:
        self.client = client

    @abstractmethod
    async def search(self, query: SearchQuery) -> SearchPage:
        raise NotImplementedError


def validate_query_egress(query: SearchQuery, provider: str) -> None:
    decision = decide_egress(
        EgressRequest(
            destination=provider,
            trust=EgressTrust.PUBLIC_EXTERNAL,
            data_classes={query.outbound_data_class},
            user_authorized=query.user_authorized_external,
            data_minimized=query.data_minimized,
        )
    )
    if not decision.allowed:
        raise ProviderError(f"{provider} query blocked by egress policy: {decision.reason_code}")


def query_text_with_domain_operators(query: SearchQuery) -> str:
    """Apply portable site operators where a provider lacks native domain filters."""

    parts = [query.text]
    if query.include_domains:
        include = " OR ".join(f"site:{domain}" for domain in query.include_domains)
        parts.append(f"({include})")
    parts.extend(f"-site:{domain}" for domain in query.exclude_domains)
    return " ".join(parts)


def bocha_natural_language_query(query: SearchQuery) -> str:
    """Bocha documents natural-language search but no stable native domain field."""

    parts = [query.text]
    if query.include_domains:
        parts.append(f"仅返回这些官方网站的结果：{', '.join(query.include_domains)}")
    if query.exclude_domains:
        parts.append(f"排除这些网站：{', '.join(query.exclude_domains)}")
    return "。".join(parts)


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
    host = (urlsplit(normalized_url).hostname or "").casefold().rstrip(".")
    if query.include_domains and not any(
        host == domain or host.endswith(f".{domain}") for domain in query.include_domains
    ):
        return None
    if any(host == domain or host.endswith(f".{domain}") for domain in query.exclude_domains):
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


_SAFE_PROVIDER_CODE = re.compile(r"^[A-Z][A-Z0-9_]{1,63}$")
_ERROR_CODE_MAP = {
    "USAGE_LIMIT_EXCEEDED": "usage_limit_exceeded",
    "SUBSCRIPTION_TOKEN_INVALID": "invalid_token",
    "RATE_LIMIT_EXCEEDED": "rate_limited",
    "TOO_MANY_REQUESTS": "rate_limited",
}


def _classified_provider_error(
    response: httpx.Response,
    provider: str,
) -> tuple[str, dict[str, Any]]:
    """Extract only explicitly allowlisted, non-secret diagnostics from error JSON."""

    status_code = response.status_code
    if status_code == 429:
        code = "rate_limited"
    elif status_code == 402:
        code = "payment_required"
    elif status_code in {401, 403}:
        code = "authentication_failed"
    elif status_code >= 500:
        code = "provider_server_error"
    else:
        code = "provider_http_error"

    try:
        payload = response.json()
    except ValueError:
        return code, {}
    if not isinstance(payload, dict):
        return code, {}
    error_payload = payload.get("error")
    if not isinstance(error_payload, dict):
        error_payload = payload

    diagnostics: dict[str, Any] = {}
    provider_code = error_payload.get("code")
    if isinstance(provider_code, str) and _SAFE_PROVIDER_CODE.fullmatch(provider_code):
        mapped_code = _ERROR_CODE_MAP.get(provider_code)
        if mapped_code:
            code = mapped_code
            diagnostics["provider_code"] = provider_code

    # Brave exposes useful account-state data. Keep only known scalar fields;
    # never persist arbitrary response text or unknown metadata.
    if provider == "brave" and code == "usage_limit_exceeded":
        meta = error_payload.get("meta")
        if isinstance(meta, dict):
            plan = meta.get("plan")
            if isinstance(plan, str) and re.fullmatch(r"[A-Za-z0-9 _-]{1,32}", plan):
                diagnostics["plan"] = plan
            for field in ("current_spend", "usage_limit"):
                value = meta.get(field)
                if isinstance(value, (int, float)) and not isinstance(value, bool):
                    diagnostics[field] = value
            limit_type = meta.get("usage_limit_type")
            if limit_type in {"daily", "monthly"}:
                diagnostics["usage_limit_type"] = limit_type
    return code, diagnostics


def raise_for_provider(response: httpx.Response, provider: str) -> None:
    try:
        response.raise_for_status()
    except httpx.HTTPStatusError as error:
        retry_after_seconds = None
        try:
            retry_after_seconds = float(response.headers.get("retry-after", ""))
        except ValueError:
            pass
        code, diagnostics = _classified_provider_error(response, provider)
        message = f"{provider} request failed with HTTP {response.status_code}: {code}"
        if code == "usage_limit_exceeded" and {
            "current_spend",
            "usage_limit",
            "usage_limit_type",
        } <= diagnostics.keys():
            message += (
                f" ({diagnostics['usage_limit_type']} spend "
                f"{diagnostics['current_spend']}/{diagnostics['usage_limit']})"
            )
        raise ProviderError(
            message,
            code=code,
            status_code=response.status_code,
            retry_after_seconds=retry_after_seconds,
            diagnostics=diagnostics,
        ) from error


def response_json(response: httpx.Response, provider: str) -> dict[str, Any]:
    try:
        payload = response.json()
    except ValueError as error:
        raise ProviderError(f"{provider} returned invalid JSON") from error
    if not isinstance(payload, dict):
        raise ProviderError(f"{provider} returned an unexpected JSON shape")
    return payload
