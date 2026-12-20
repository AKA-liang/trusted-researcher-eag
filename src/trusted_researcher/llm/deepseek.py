"""DeepSeek OpenAI-compatible structured output adapter."""

from __future__ import annotations

import json
import os
import re
from time import perf_counter
from typing import Literal

import httpx

from .base import LLMProvider, ModelProviderError, StructuredModelResponse


_JSON_FENCE = re.compile(r"^```(?:json)?\s*(.*?)\s*```$", re.IGNORECASE | re.DOTALL)


def _balanced_root_object(value: str) -> str | None:
    """Extract one complete root object without changing bytes inside JSON strings."""

    start = value.find("{")
    if start < 0:
        return None
    depth = 0
    in_string = False
    escaped = False
    for index in range(start, len(value)):
        character = value[index]
        if in_string:
            if escaped:
                escaped = False
            elif character == "\\":
                escaped = True
            elif character == '"':
                in_string = False
            continue
        if character == '"':
            in_string = True
        elif character == "{":
            depth += 1
        elif character == "}":
            depth -= 1
            if depth == 0:
                return value[start : index + 1]
    return None


def _remove_trailing_commas(value: str) -> tuple[str, int]:
    """Remove commas before a closing object/array token, never inside strings."""

    output: list[str] = []
    in_string = False
    escaped = False
    removed = 0
    index = 0
    while index < len(value):
        character = value[index]
        if in_string:
            output.append(character)
            if escaped:
                escaped = False
            elif character == "\\":
                escaped = True
            elif character == '"':
                in_string = False
            index += 1
            continue
        if character == '"':
            in_string = True
            output.append(character)
            index += 1
            continue
        if character == ",":
            lookahead = index + 1
            while lookahead < len(value) and value[lookahead].isspace():
                lookahead += 1
            if lookahead < len(value) and value[lookahead] in "}]":
                removed += 1
                index += 1
                continue
        output.append(character)
        index += 1
    return "".join(output), removed


def parse_json_object(raw_content: str) -> tuple[dict, tuple[str, ...]]:
    """Parse common provider wrappers with explicit, syntax-only recovery records."""

    stripped = raw_content.lstrip("\ufeff").strip()
    candidates: list[tuple[str, tuple[str, ...]]] = [(stripped, ())]
    fenced = _JSON_FENCE.match(stripped)
    if fenced:
        candidates.append((fenced.group(1).strip(), ("removed_markdown_json_fence",)))
    balanced = _balanced_root_object(stripped)
    if balanced is not None and balanced != stripped:
        candidates.append((balanced, ("extracted_first_balanced_json_object",)))

    last_error: json.JSONDecodeError | None = None
    seen: set[str] = set()
    for candidate, repairs in candidates:
        if candidate in seen:
            continue
        seen.add(candidate)
        try:
            parsed = json.loads(candidate)
        except json.JSONDecodeError as error:
            last_error = error
            without_trailing, removed = _remove_trailing_commas(candidate)
            if not removed:
                continue
            try:
                parsed = json.loads(without_trailing)
            except json.JSONDecodeError as repaired_error:
                last_error = repaired_error
                continue
            repairs = (*repairs, f"removed_trailing_commas:{removed}")
        if not isinstance(parsed, dict):
            raise ValueError("JSON root must be an object")
        return parsed, repairs
    if last_error is not None:
        raise last_error
    raise json.JSONDecodeError("No JSON object found", stripped, 0)


class DeepSeekProvider(LLMProvider):
    name = "deepseek"

    def __init__(
        self,
        *,
        api_key: str,
        base_url: str,
        model: str,
        timeout_seconds: float | None = None,
        thinking_enabled: bool = True,
        reasoning_effort: Literal["high", "max"] = "high",
    ) -> None:
        self.api_key = api_key
        self.base_url = base_url.rstrip("/")
        self.model = model
        configured_timeout = timeout_seconds
        if configured_timeout is None:
            try:
                configured_timeout = float(
                    os.environ.get("DEEPSEEK_REQUEST_TIMEOUT_SECONDS", "90")
                )
            except ValueError as error:
                raise ValueError(
                    "DEEPSEEK_REQUEST_TIMEOUT_SECONDS must be a number"
                ) from error
        if not 5 <= configured_timeout <= 600:
            raise ValueError("DeepSeek timeout must be between 5 and 600 seconds")
        self.timeout_seconds = configured_timeout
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
            if not isinstance(raw_content, str):
                raise TypeError("content is not a string")
            content, structured_response_repairs = parse_json_object(raw_content)
        except (TypeError, ValueError, json.JSONDecodeError) as error:
            if isinstance(error, json.JSONDecodeError):
                diagnostics.update(
                    {
                        "json_error_line": error.lineno,
                        "json_error_column": error.colno,
                        "json_error_position": error.pos,
                    }
                )
            raise ModelProviderError(
                "invalid_structured_response",
                "DeepSeek returned invalid JSON",
                raw_content=raw_content if isinstance(raw_content, str) else None,
                diagnostics=diagnostics,
            ) from error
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
            structured_response_repairs=structured_response_repairs,
        )
