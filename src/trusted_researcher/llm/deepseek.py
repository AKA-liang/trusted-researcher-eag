"""DeepSeek OpenAI-compatible structured output adapter."""

from __future__ import annotations

import json
from time import perf_counter
from typing import Literal

import httpx

from .base import LLMProvider, ModelProviderError, StructuredModelResponse


class DeepSeekProvider(LLMProvider):
    name = "deepseek"

    def __init__(
        self,
        *,
        api_key: str,
        base_url: str,
        model: str,
        timeout_seconds: float = 120,
        thinking_enabled: bool = True,
        reasoning_effort: Literal["high", "max"] = "high",
    ) -> None:
        self.api_key = api_key
        self.base_url = base_url.rstrip("/")
        self.model = model
        self.timeout_seconds = timeout_seconds
        self.thinking_enabled = thinking_enabled
        self.reasoning_effort = reasoning_effort

    def generate_json(
        self,
        *,
        system_prompt: str,
        user_prompt: str,
        max_tokens: int = 8000,
    ) -> StructuredModelResponse:
        started = perf_counter()
        request_body = {
            "model": self.model,
            "messages": [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_prompt},
            ],
            "max_tokens": max_tokens,
            "response_format": {"type": "json_object"},
            "thinking": {"type": "enabled" if self.thinking_enabled else "disabled"},
        }
        if self.thinking_enabled:
            request_body["reasoning_effort"] = self.reasoning_effort
        else:
            request_body["temperature"] = 0
        try:
            response = httpx.post(
                f"{self.base_url}/chat/completions",
                headers={
                    "Authorization": f"Bearer {self.api_key}",
                    "Content-Type": "application/json",
                },
                json=request_body,
                timeout=self.timeout_seconds,
            )
        except httpx.HTTPError as error:
            raise ModelProviderError("transport_error", type(error).__name__) from error
        latency_ms = max(0.0, (perf_counter() - started) * 1000)
        if response.status_code >= 400:
            raise ModelProviderError(
                "http_error",
                f"DeepSeek request failed with HTTP {response.status_code}",
                status_code=response.status_code,
            )
        try:
            payload = response.json()
            choice = payload["choices"][0]
            message = choice["message"]
            raw_content = message["content"]
            reasoning_content = message.get("reasoning_content")
        except (KeyError, IndexError, TypeError, ValueError) as error:
            raise ModelProviderError("invalid_response_shape", "DeepSeek returned an invalid response shape") from error
        usage = payload.get("usage") or {}
        diagnostics = {
            "model": str(payload.get("model") or self.model),
            "request_id": response.headers.get("x-request-id") or payload.get("id"),
            "latency_ms": latency_ms,
            "input_tokens": usage.get("prompt_tokens"),
            "prompt_cache_hit_tokens": usage.get("prompt_cache_hit_tokens"),
            "prompt_cache_miss_tokens": usage.get("prompt_cache_miss_tokens"),
            "output_tokens": usage.get("completion_tokens"),
            "total_tokens": usage.get("total_tokens"),
            "finish_reason": choice.get("finish_reason"),
            # We deliberately do not persist or expose raw chain-of-thought.
            "thinking_enabled": self.thinking_enabled,
            "reasoning_effort": self.reasoning_effort if self.thinking_enabled else None,
            "reasoning_character_count": (
                len(reasoning_content) if isinstance(reasoning_content, str) else 0
            ),
        }
        try:
            content = json.loads(raw_content)
        except (TypeError, ValueError, json.JSONDecodeError) as error:
            raise ModelProviderError(
                "invalid_structured_response",
                "DeepSeek returned invalid JSON",
                raw_content=raw_content if isinstance(raw_content, str) else None,
                diagnostics=diagnostics,
            ) from error
        if not isinstance(content, dict):
            raise ModelProviderError("invalid_structured_response", "DeepSeek JSON root must be an object")
        return StructuredModelResponse(
            content=content,
            model=str(payload.get("model") or self.model),
            request_id=diagnostics["request_id"],
            latency_ms=latency_ms,
            input_tokens=usage.get("prompt_tokens"),
            prompt_cache_hit_tokens=usage.get("prompt_cache_hit_tokens"),
            prompt_cache_miss_tokens=usage.get("prompt_cache_miss_tokens"),
            output_tokens=usage.get("completion_tokens"),
            total_tokens=usage.get("total_tokens"),
            finish_reason=diagnostics["finish_reason"],
            thinking_enabled=self.thinking_enabled,
            reasoning_effort=diagnostics["reasoning_effort"],
            reasoning_character_count=diagnostics["reasoning_character_count"],
        )
