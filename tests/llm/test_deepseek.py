from __future__ import annotations

from typing import Any

import httpx

from trusted_researcher.llm.deepseek import DeepSeekProvider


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
