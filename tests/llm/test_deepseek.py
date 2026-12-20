from __future__ import annotations

from typing import Any

import httpx
import pytest

from trusted_researcher.llm.base import ModelProviderError
from trusted_researcher.llm.deepseek import DeepSeekProvider, parse_json_object


def _response(request: httpx.Request) -> httpx.Response:
    return httpx.Response(
        200,
        request=request,
        headers={"x-request-id": "req-test"},
        json={
            "id": "chat-test",
            "model": "deepseek-v4-pro",
            "choices": [
                {
                    "message": {
                        "content": '{"answer":"ok"}',
                        "reasoning_content": "private reasoning",
                    },
                    "finish_reason": "stop",
                }
            ],
            "usage": {
                "prompt_tokens": 10,
                "completion_tokens": 20,
                "total_tokens": 30,
            },
        },
    )


def test_thinking_request_uses_v4_pro_high_without_temperature(monkeypatch: Any) -> None:
    captured: dict[str, Any] = {}

    def fake_post(url: str, **kwargs: Any) -> httpx.Response:
        captured.update({"url": url, **kwargs})
        request = httpx.Request("POST", url)
        return _response(request)

    monkeypatch.setattr(httpx, "post", fake_post)
    provider = DeepSeekProvider(
        api_key="test-key",
        base_url="https://api.deepseek.com",
        model="deepseek-v4-pro",
        thinking_enabled=True,
        reasoning_effort="high",
    )

    result = provider.generate_json(
        system_prompt="Return JSON.",
        user_prompt="Test.",
        max_tokens=100,
    )

    body = captured["json"]
    assert body["model"] == "deepseek-v4-pro"
    assert body["thinking"] == {"type": "enabled"}
    assert body["reasoning_effort"] == "high"
    assert "temperature" not in body
    assert result.content == {"answer": "ok"}
    assert result.thinking_enabled is True
    assert result.reasoning_effort == "high"
    assert result.reasoning_character_count == len("private reasoning")
    assert "private reasoning" not in repr(result)


def test_non_thinking_request_is_deterministic(monkeypatch: Any) -> None:
    captured: dict[str, Any] = {}

    def fake_post(url: str, **kwargs: Any) -> httpx.Response:
        captured.update(kwargs)
        return _response(httpx.Request("POST", url))

    monkeypatch.setattr(httpx, "post", fake_post)
    provider = DeepSeekProvider(
        api_key="test-key",
        base_url="https://api.deepseek.com",
        model="deepseek-v4-pro",
        thinking_enabled=False,
    )
    result = provider.generate_json(system_prompt="JSON", user_prompt="Test", max_tokens=100)

    assert captured["json"]["thinking"] == {"type": "disabled"}
    assert captured["json"]["temperature"] == 0
    assert "reasoning_effort" not in captured["json"]
    assert result.thinking_enabled is False
    assert result.reasoning_effort is None


def test_request_timeout_is_bounded_and_configurable(monkeypatch: Any) -> None:
    captured: dict[str, Any] = {}

    def fake_post(url: str, **kwargs: Any) -> httpx.Response:
        captured.update(kwargs)
        return _response(httpx.Request("POST", url))

    monkeypatch.setenv("DEEPSEEK_REQUEST_TIMEOUT_SECONDS", "45")
    monkeypatch.setattr(httpx, "post", fake_post)
    provider = DeepSeekProvider(
        api_key="test-key",
        base_url="https://api.deepseek.com",
        model="deepseek-v4-pro",
    )
    provider.generate_json(system_prompt="JSON", user_prompt="Test", max_tokens=100)
    assert provider.timeout_seconds == 45
    assert captured["timeout"] == 45


@pytest.mark.parametrize("value", ["not-a-number", "4", "601"])
def test_invalid_request_timeout_is_rejected(monkeypatch: Any, value: str) -> None:
    monkeypatch.setenv("DEEPSEEK_REQUEST_TIMEOUT_SECONDS", value)
    with pytest.raises(ValueError, match="timeout|must be a number"):
        DeepSeekProvider(
            api_key="test-key",
            base_url="https://api.deepseek.com",
            model="deepseek-v4-pro",
        )


@pytest.mark.parametrize(
    ("raw", "expected_repairs"),
    [
        ('```json\n{"answer":"ok"}\n```', ("removed_markdown_json_fence",)),
        ('Result follows: {"answer":"ok"} End.', ("extracted_first_balanced_json_object",)),
        ('{"answer":"ok",}', ("removed_trailing_commas:1",)),
        (
            '{"items":[{"text":",} remains text",},],}',
            ("removed_trailing_commas:3",),
        ),
    ],
)
def test_json_object_recovery_is_syntax_only_and_audited(
    raw: str, expected_repairs: tuple[str, ...]
) -> None:
    content, repairs = parse_json_object(raw)
    assert content["answer"] == "ok" if "answer" in content else content["items"][0]["text"] == ",} remains text"
    assert repairs == expected_repairs


def test_invalid_json_exposes_location_without_reasoning(monkeypatch: Any) -> None:
    def fake_post(url: str, **_: Any) -> httpx.Response:
        request = httpx.Request("POST", url)
        return httpx.Response(
            200,
            request=request,
            json={
                "model": "deepseek-v4-pro",
                "choices": [
                    {
                        "message": {"content": '{"answer":', "reasoning_content": "private"},
                        "finish_reason": "length",
                    }
                ],
                "usage": {"completion_tokens": 10},
            },
        )

    monkeypatch.setattr(httpx, "post", fake_post)
    provider = DeepSeekProvider(
        api_key="test-key",
        base_url="https://api.deepseek.com",
        model="deepseek-v4-pro",
    )
    with pytest.raises(ModelProviderError) as caught:
        provider.generate_json(system_prompt="JSON", user_prompt="Test", max_tokens=100)
    assert caught.value.code == "invalid_structured_response"
    assert caught.value.diagnostics["json_error_line"] == 1
    assert caught.value.diagnostics["finish_reason"] == "length"
    assert "private" not in str(caught.value.diagnostics)
