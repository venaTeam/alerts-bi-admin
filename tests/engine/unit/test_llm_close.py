"""``close_client`` releases whichever SDK client the selected adapter owns."""

from __future__ import annotations

from types import SimpleNamespace

from src.engine.api.service import close_client
from src.engine.config.llm import LlmConfig
from src.engine.llm.anthropic_client import AnthropicLlmClient
from src.engine.llm.fake import FakeLlmClient
from src.engine.llm.openai_client import OpenAiLlmClient


class _Sdk(SimpleNamespace):
    closed = 0

    def close(self) -> None:
        self.closed += 1


OPENAI = LlmConfig(True, "https://model.invalid/v1", "test", "deployment", 1000, 200, False)
ANTHROPIC = LlmConfig(
    True, "", "sk-test", "claude-opus-5-5", 1000, 200, False, provider="anthropic"
)


def test_close_client_closes_both_adapters() -> None:
    openai_sdk, anthropic_sdk = _Sdk(), _Sdk()
    close_client(OpenAiLlmClient(OPENAI, openai_sdk))
    close_client(AnthropicLlmClient(ANTHROPIC, anthropic_sdk))
    assert (openai_sdk.closed, anthropic_sdk.closed) == (1, 1)


def test_adapters_close_their_own_sdk_client() -> None:
    openai_sdk, anthropic_sdk = _Sdk(), _Sdk()
    OpenAiLlmClient(OPENAI, openai_sdk).close()
    AnthropicLlmClient(ANTHROPIC, anthropic_sdk).close()
    assert (openai_sdk.closed, anthropic_sdk.closed) == (1, 1)


def test_close_client_needs_no_edit_for_a_new_provider() -> None:
    class NewProvider(FakeLlmClient):
        closed = False

        def close(self) -> None:
            self.closed = True

    client = NewProvider()
    close_client(client)
    assert client.closed


def test_close_client_ignores_clients_with_nothing_to_close() -> None:
    close_client(None)
    close_client(FakeLlmClient())
