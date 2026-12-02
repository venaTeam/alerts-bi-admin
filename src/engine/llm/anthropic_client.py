"""Anthropic adapter, selected by ``LLM_PROVIDER=anthropic`` (local runs on a Claude key).

Same contract as the OpenAI adapter, including ``max_retries=0``: the pipeline owns the
three-attempt policy and the audit trail, so the SDK must never retry on its own.

``temperature`` is omitted because Claude 4.7+ rejects values below 1. ``maxLength`` is
dropped from the schema because structured outputs do not support string length;
``response.py`` still enforces the 1,000-character justification cap on the reply.
"""

from __future__ import annotations

import math
from typing import Any

from anthropic import Anthropic, AnthropicError, APIStatusError, APITimeoutError

from ..config import LlmConfig
from .client import Completion, LlmTransportError
from .response import response_json_schema

__all__ = ["AnthropicLlmClient", "schema_for_claude"]

#: ``max_tokens`` is required by the API; used when ``LLM_MAX_COMPLETION_TOKENS`` is unset.
#: Sized for a 200-verdict batch plus adaptive thinking; the SDK expects streaming at this size.
DEFAULT_MAX_TOKENS = 64000

#: The SDK reads ``ANTHROPIC_BASE_URL`` (then a profile) when given no base URL, which would
#: send the key to whatever host the environment names; an explicit default stops that.
ANTHROPIC_API_URL = "https://api.anthropic.com"


def schema_for_claude() -> dict[str, Any]:
    """The response schema with every ``maxLength`` removed."""

    def strip(node: Any) -> Any:
        if isinstance(node, dict):
            return {key: strip(value) for key, value in node.items() if key != "maxLength"}
        if isinstance(node, list):
            return [strip(item) for item in node]
        return node

    schema: dict[str, Any] = strip(response_json_schema())
    return schema


def _retry_after(exc: AnthropicError) -> float | None:
    """The delay in seconds from a ``Retry-After`` header on an HTTP error, if usable.

    Only the delta-seconds form is read; an HTTP-date or garbage value is ignored and the
    pipeline's own backoff applies.
    """
    if not isinstance(exc, APIStatusError):
        return None
    try:
        seconds = float(exc.response.headers.get("retry-after", ""))
    except ValueError:
        return None
    return seconds if math.isfinite(seconds) and seconds >= 0 else None


class AnthropicLlmClient:
    requires_audit = True

    def __init__(self, config: LlmConfig, client: Any | None = None) -> None:
        if not config.model:
            raise ValueError("LLM_MODEL is required to call the model")
        if not config.api_key:
            # Engine settings are the only source: neither the SDK's ANTHROPIC_API_KEY fallback
            # nor its ANTHROPIC_BASE_URL one applies (see ANTHROPIC_API_URL).
            raise ValueError("LLM_API_KEY is required to call the model")
        self.config = config
        self.model_version = config.model_revision or config.model
        self.client: Any = client or Anthropic(
            api_key=config.api_key,
            base_url=config.base_url or ANTHROPIC_API_URL,
            timeout=config.timeout_ms / 1000,
            max_retries=0,
        )

    def close(self) -> None:
        self.client.close()

    def complete(
        self, *, system_prompt: str, request_text: str, batch_id: str, attempt: int
    ) -> Completion:
        try:
            with self.client.messages.stream(
                model=self.config.model,
                max_tokens=self.config.max_completion_tokens or DEFAULT_MAX_TOKENS,
                # The breakpoint is on the shared system prompt: the per-batch user message
                # differs every call, so a top-level breakpoint would never be read back.
                system=[
                    {
                        "type": "text",
                        "text": system_prompt,
                        "cache_control": {"type": "ephemeral"},
                    }
                ],
                messages=[{"role": "user", "content": request_text}],
                output_config={"format": {"type": "json_schema", "schema": schema_for_claude()}},
            ) as stream:
                message = stream.get_final_message()
        except APITimeoutError as exc:
            raise LlmTransportError("model request timed out", "timeout") from exc
        except AnthropicError as exc:
            raise LlmTransportError(
                f"model request failed: {type(exc).__name__}",
                "transport",
                retry_after=_retry_after(exc),
            ) from exc

        usage = message.usage
        metadata = {
            "model": message.model,
            "finish_reason": message.stop_reason,
            "input_tokens": usage.input_tokens,
            "output_tokens": usage.output_tokens,
            "cached_tokens": usage.cache_read_input_tokens,
        }
        # Thinking blocks (claude-opus-5-5) are not part of the answer.
        text = "".join(block.text for block in message.content if block.type == "text")
        if message.stop_reason == "refusal":
            raise LlmTransportError(
                "model refused the request", "refusal", metadata=metadata, response_text=text
            )
        if message.stop_reason != "end_turn":
            raise LlmTransportError(
                "model did not complete the response",
                "incomplete",
                metadata=metadata,
                response_text=text,
            )
        if text.strip() == "":
            raise LlmTransportError("model returned an empty message", "empty", metadata=metadata)
        return Completion(text, metadata)
