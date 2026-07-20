"""Reproducible token-cost estimates from a frozen provider price snapshot."""

from __future__ import annotations

from typing import Any


def estimate_token_cost(
    pricing: Any,
    *,
    input_tokens: int | None,
    prompt_cache_hit_tokens: int | None,
    prompt_cache_miss_tokens: int | None,
    output_tokens: int | None,
) -> tuple[float | None, str]:
    if input_tokens is None and output_tokens is None:
        return None, "usage_unavailable"
    if prompt_cache_hit_tokens is None or prompt_cache_miss_tokens is None:
        hit_tokens = 0
        miss_tokens = input_tokens or 0
        basis = "conservative_all_input_cache_miss"
    else:
        hit_tokens = prompt_cache_hit_tokens
        miss_tokens = prompt_cache_miss_tokens
        basis = "provider_cache_breakdown"
    cost = (
        hit_tokens * pricing.input_cache_hit_per_million
        + miss_tokens * pricing.input_cache_miss_per_million
        + (output_tokens or 0) * pricing.output_per_million
    ) / 1_000_000
    return round(cost, 9), basis
