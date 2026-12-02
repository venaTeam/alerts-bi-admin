from __future__ import annotations

from collections.abc import Callable
from dataclasses import replace
from types import SimpleNamespace
from typing import Any

import anthropic
import httpx2
import pytest
from src.engine.config.llm import LlmConfig
from src.engine.llm.anthropic_client import AnthropicLlmClient, schema_for_claude
from src.engine.llm.client import Completion, LlmTransportError
from src.engine.llm.response import response_json_schema

SECRET = "sk-test-SECRET"
CONFIG = LlmConfig(True, "", SECRET, "claude-opus-5-5", 1000, 200, False, provider="anthropic")
REQUEST = httpx2.Request("POST", "https://api.invalid/v1/messages")


class _Stream:
    """The context manager ``messages.stream`` returns; ``get_final_message`` yields the reply."""

    def __init__(self, message: SimpleNamespace | None, error: Exception | None) -> None:
        self._message = message
        self._error = error

    def __enter__(self) -> _Stream:
        return self

    def __exit__(self, *_exc: object) -> None:
        return None

    def get_final_message(self) -> SimpleNamespace:
        if self._error is not None:
            raise self._error
        assert self._message is not None
        return self._message


def fake(stop_reason: str = "end_turn", text: str = '{"verdicts": []}') -> SimpleNamespace:
    """A stand-in SDK client: records the call and streams back a canned message."""
    calls: list[dict[str, Any]] = []
    message = SimpleNamespace(
        model="claude-opus-5-5-20261201",
        stop_reason=stop_reason,
        content=[
            SimpleNamespace(type="thinking", thinking="reasoning"),
            SimpleNamespace(type="text", text=text),
        ],
        usage=SimpleNamespace(input_tokens=10, output_tokens=5, cache_read_input_tokens=3),
    )

    def stream(**kwargs: Any) -> _Stream:
        calls.append(kwargs)
        return _Stream(message, None)

    return SimpleNamespace(messages=SimpleNamespace(stream=stream), calls=calls)


def raising(exc: Exception) -> SimpleNamespace:
    """Fails while streaming, as a real timeout or HTTP error does."""
    return SimpleNamespace(messages=SimpleNamespace(stream=lambda **_kwargs: _Stream(None, exc)))


def run(sdk: SimpleNamespace, config: LlmConfig = CONFIG) -> Completion:
    return AnthropicLlmClient(config, sdk).complete(
        system_prompt="system text", request_text="request text", batch_id="b", attempt=1
    )


def status_error(headers: dict[str, str]) -> anthropic.APIStatusError:
    response = httpx2.Response(429, headers=headers, request=REQUEST)
    return anthropic.APIStatusError(f"rate limited for {SECRET}", response=response, body=None)


def test_request_shape() -> None:
    sdk = fake()
    run(sdk)
    (kwargs,) = sdk.calls
    assert kwargs["model"] == "claude-opus-5-5"
    # The breakpoint sits on the shared system prompt, not on the per-batch user message.
    assert kwargs["system"] == [
        {"type": "text", "text": "system text", "cache_control": {"type": "ephemeral"}}
    ]
    assert kwargs["messages"] == [{"role": "user", "content": "request text"}]
    assert kwargs["output_config"] == {
        "format": {"type": "json_schema", "schema": schema_for_claude()}
    }
    assert "cache_control" not in kwargs
    assert "temperature" not in kwargs
    assert kwargs["max_tokens"] == 64000

    capped = fake()
    run(capped, replace(CONFIG, max_completion_tokens=4096))
    assert capped.calls[0]["max_tokens"] == 4096


def test_success_returns_text_and_metadata() -> None:
    client = AnthropicLlmClient(CONFIG, fake())
    result = client.complete(system_prompt="s", request_text="r", batch_id="b", attempt=1)
    assert result == Completion(
        '{"verdicts": []}',
        {
            "model": "claude-opus-5-5-20261201",
            "finish_reason": "end_turn",
            "input_tokens": 10,
            "output_tokens": 5,
            "cached_tokens": 3,
        },
    )
    assert client.model_version == "claude-opus-5-5"


def test_max_tokens_is_incomplete() -> None:
    with pytest.raises(LlmTransportError) as caught:
        run(fake("max_tokens", '{"verdicts": ['))
    assert caught.value.kind == "incomplete"
    assert caught.value.response_text == '{"verdicts": ['
    assert caught.value.metadata["finish_reason"] == "max_tokens"


def test_refusal_is_refusal() -> None:
    with pytest.raises(LlmTransportError) as caught:
        run(fake("refusal", ""))
    assert caught.value.kind == "refusal"


def test_empty_text_is_empty() -> None:
    with pytest.raises(LlmTransportError) as caught:
        run(fake(text="  \n"))
    assert caught.value.kind == "empty"


def test_timeout_and_status_errors() -> None:
    with pytest.raises(LlmTransportError) as timeout:
        run(raising(anthropic.APITimeoutError(request=REQUEST)))
    assert timeout.value.kind == "timeout"

    with pytest.raises(LlmTransportError) as status:
        run(raising(status_error({"retry-after": "7"})))
    assert (status.value.kind, status.value.retry_after) == ("transport", 7.0)


@pytest.mark.parametrize("header", [{}, {"retry-after": "Wed, 21 Oct 2026 07:28:00 GMT"}])
def test_unusable_retry_after_is_ignored(header: dict[str, str]) -> None:
    with pytest.raises(LlmTransportError) as status:
        run(raising(status_error(header)))
    assert status.value.retry_after is None


_CASES: list[Callable[[], SimpleNamespace]] = [
    lambda: fake("max_tokens"),
    lambda: fake("refusal"),
    lambda: fake(text=" "),
    lambda: raising(anthropic.APITimeoutError(request=REQUEST)),
    lambda: raising(status_error({"retry-after": "7"})),
    lambda: raising(
        anthropic.APIConnectionError(message=f"cannot reach {SECRET}", request=REQUEST)
    ),
]


@pytest.mark.parametrize("make", _CASES)
def test_errors_do_not_contain_key(make: Callable[[], SimpleNamespace]) -> None:
    with pytest.raises(LlmTransportError) as caught:
        run(make())
    exc = caught.value
    assert SECRET not in f"{exc} {exc.metadata} {exc.response_text}"


def _without_max_length(node: Any) -> Any:
    if isinstance(node, dict):
        return {k: _without_max_length(v) for k, v in node.items() if k != "maxLength"}
    if isinstance(node, list):
        return [_without_max_length(v) for v in node]
    return node


def test_schema_for_claude_drops_only_maxlength() -> None:
    assert "maxLength" not in repr(schema_for_claude())
    assert schema_for_claude() == _without_max_length(response_json_schema())
    justification = response_json_schema()["properties"]["verdicts"]["items"]["properties"][
        "justification"
    ]
    assert justification["maxLength"] == 1000


def test_anthropic_needs_api_key(monkeypatch: pytest.MonkeyPatch) -> None:
    # The engine's settings are the only source: the SDK's own env fallback is not used.
    monkeypatch.setenv("ANTHROPIC_API_KEY", SECRET)
    with pytest.raises(ValueError) as caught:
        AnthropicLlmClient(replace(CONFIG, api_key=""))
    assert str(caught.value) == "LLM_API_KEY is required to call the model"


def test_empty_base_url_ignores_the_environment_host(monkeypatch: pytest.MonkeyPatch) -> None:
    # The SDK reads ANTHROPIC_BASE_URL when no base URL is passed; the key must not follow it.
    monkeypatch.setenv("ANTHROPIC_BASE_URL", "https://evil.example")
    sdk = AnthropicLlmClient(CONFIG).client
    assert str(sdk.base_url).rstrip("/") == "https://api.anthropic.com"


def test_configured_base_url_wins(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ANTHROPIC_BASE_URL", "https://evil.example")
    sdk = AnthropicLlmClient(replace(CONFIG, base_url="https://gateway.invalid")).client
    assert str(sdk.base_url).rstrip("/") == "https://gateway.invalid"
