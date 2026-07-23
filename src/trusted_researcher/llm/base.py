"""Provider-neutral structured model interface."""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass
from typing import Any


class ModelProviderError(RuntimeError):
    """Sanitized provider error that must not contain credentials or raw bodies."""

    def __init__(
        self,
        code: str,
        message: str,
        *,
        status_code: int | None = None,
        raw_content: str | None = None,
        diagnostics: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.status_code = status_code
        self.raw_content = raw_content
        self.diagnostics = diagnostics or {}


@dataclass(frozen=True, slots=True)
class StructuredModelResponse:
    content: dict[str, Any]
    model: str
    request_id: str | None
    latency_ms: float
    input_tokens: int | None
    prompt_cache_hit_tokens: int | None
    prompt_cache_miss_tokens: int | None
    output_tokens: int | None
    total_tokens: int | None
    finish_reason: str | None
    thinking_enabled: bool = False
    reasoning_effort: str | None = None
    reasoning_character_count: int = 0
    structured_response_repairs: tuple[str, ...] = ()


class LLMProvider(ABC):
    name: str
    model: str

    @abstractmethod
    def generate_json(
        self,
        *,
        system_prompt: str,
        user_prompt: str,
        max_tokens: int,
    ) -> StructuredModelResponse:
        raise NotImplementedError
