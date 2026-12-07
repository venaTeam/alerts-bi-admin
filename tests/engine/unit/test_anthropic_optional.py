"""The Anthropic SDK is a local-run extra: the production image installs ``--only main``."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest
from src.engine.config import load_config
from src.engine.llm.openai_client import OpenAiLlmClient
from src.engine.run.orchestrator import select_llm_client

ROOT = Path(__file__).resolve().parents[3]


def _enable_model(monkeypatch: pytest.MonkeyPatch, provider: str) -> None:
    monkeypatch.setenv("LLM_ENABLED", "true")
    monkeypatch.setenv("LLM_PROVIDER", provider)
    monkeypatch.setenv("LLM_BASE_URL", "https://model.invalid/v1")
    monkeypatch.setenv("LLM_API_KEY", "sk-test-SECRET")
    monkeypatch.setenv("LLM_MODEL", "some-model")


@pytest.fixture
def anthropic_missing(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setitem(sys.modules, "anthropic", None)
    # A cached adapter module would hide the missing SDK from the lazy import.
    monkeypatch.delitem(sys.modules, "src.engine.llm.anthropic_client", raising=False)


@pytest.mark.usefixtures("anthropic_missing")
def test_openai_provider_does_not_need_the_anthropic_sdk(monkeypatch: pytest.MonkeyPatch) -> None:
    _enable_model(monkeypatch, "openai")
    client, _ = select_llm_client(load_config(), use_llm=True)
    assert isinstance(client, OpenAiLlmClient)


@pytest.mark.usefixtures("anthropic_missing")
def test_anthropic_provider_without_the_sdk_names_the_group(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _enable_model(monkeypatch, "anthropic")
    with pytest.raises(ValueError, match=r"poetry sync --with anthropic"):
        select_llm_client(load_config(), use_llm=True)


def test_production_modules_import_without_the_anthropic_sdk() -> None:
    # A fresh interpreter: the modules under test are already imported in this process.
    code = (
        "import sys; sys.modules['anthropic'] = None; "
        "import src.engine.run.orchestrator, src.engine.api.service"
    )
    result = subprocess.run(
        [sys.executable, "-c", code], cwd=ROOT, capture_output=True, text=True, check=False
    )
    assert result.returncode == 0, result.stderr
