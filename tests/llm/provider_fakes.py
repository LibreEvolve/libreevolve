"""Offline fake provider SDKs shared by the registry and ensemble tests.

Each fake replaces a provider module's lazy SDK loader, so these tests behave
the same whether or not the ``[providers]`` extra is installed, and never
reach the network (sockets are blocked by the ``offline_providers`` fixture).
"""

from __future__ import annotations

import socket
from types import ModuleType, SimpleNamespace

import pytest

import libreevolve.llm.anthropic as anthropic_module
import libreevolve.llm.gemini as gemini_module
import libreevolve.llm.ollama as ollama_module
import libreevolve.llm.openai as openai_module

FAKE_PROVIDER_KEY = "fake-provider-key-for-offline-tests"  # pragma: allowlist secret


class ProviderFakes:
    """Records every client construction and request made through the fakes."""

    def __init__(self) -> None:
        self.constructed: dict[str, list[dict]] = {
            "anthropic": [],
            "openai": [],
            "ollama": [],
            "gemini": [],
        }
        self.requests: dict[str, list[dict]] = {
            "anthropic": [],
            "openai": [],
            "ollama": [],
            "gemini": [],
        }
        self.replies: dict[str, str] = {
            "anthropic": "anthropic reply",
            "openai": "openai reply",
            "ollama": "ollama reply",
            "gemini": "gemini reply",
        }

    # -- Anthropic Messages ----------------------------------------------
    def anthropic_sdk(self) -> ModuleType:
        fakes = self
        sdk = ModuleType("anthropic")

        class APIError(Exception):
            pass

        sdk.APIConnectionError = APIError
        sdk.APITimeoutError = APIError
        sdk.APIStatusError = APIError
        sdk.RateLimitError = APIError

        class Anthropic:
            def __init__(self, **kwargs):
                fakes.constructed["anthropic"].append(kwargs)
                self.messages = SimpleNamespace(create=self._create)

            def _create(self, **kwargs):
                fakes.requests["anthropic"].append(kwargs)
                return SimpleNamespace(
                    id="msg_fake",
                    _request_id="req_fake",
                    type="message",
                    role="assistant",
                    model=kwargs["model"],
                    stop_reason="end_turn",
                    content=[SimpleNamespace(type="text", text=fakes.replies["anthropic"])],
                    usage=SimpleNamespace(input_tokens=10, output_tokens=5),
                )

        sdk.Anthropic = Anthropic
        return sdk

    # -- OpenAI Chat Completions -----------------------------------------
    def openai_sdk(self) -> ModuleType:
        fakes = self
        sdk = ModuleType("openai")

        class OpenAI:
            def __init__(self, **kwargs):
                fakes.constructed["openai"].append(kwargs)
                self.chat = SimpleNamespace(completions=SimpleNamespace(create=self._create))

            def _create(self, **kwargs):
                fakes.requests["openai"].append(kwargs)
                message = SimpleNamespace(
                    content=fakes.replies["openai"], refusal=None, tool_calls=None
                )
                return SimpleNamespace(
                    id="chatcmpl-fake",
                    _request_id="req_fake",
                    choices=[SimpleNamespace(message=message, finish_reason="stop")],
                    usage=SimpleNamespace(
                        prompt_tokens=11,
                        completion_tokens=7,
                        total_tokens=18,
                        prompt_tokens_details=SimpleNamespace(cached_tokens=0),
                        completion_tokens_details=SimpleNamespace(reasoning_tokens=0),
                    ),
                    system_fingerprint="fp_fake",
                    service_tier="default",
                )

        sdk.OpenAI = OpenAI
        return sdk

    # -- Ollama chat ------------------------------------------------------
    def ollama_sdk(self) -> ModuleType:
        fakes = self
        sdk = ModuleType("ollama")

        class Client:
            def __init__(self, **kwargs):
                fakes.constructed["ollama"].append(kwargs)

            def chat(self, **kwargs):
                fakes.requests["ollama"].append(kwargs)
                return {
                    "model": kwargs["model"],
                    "created_at": "2026-01-01T00:00:00Z",
                    "message": {"role": "assistant", "content": fakes.replies["ollama"]},
                    "done": True,
                    "done_reason": "stop",
                    "prompt_eval_count": 12,
                    "eval_count": 7,
                }

        sdk.Client = Client
        return sdk

    # -- Gemini generate_content -----------------------------------------
    def genai_module(self) -> SimpleNamespace:
        fakes = self

        class Models:
            def generate_content(self, *, model, contents, config):
                fakes.requests["gemini"].append(
                    {"model": model, "contents": contents, "config": config}
                )
                part = SimpleNamespace(
                    text=fakes.replies["gemini"], thought=None, function_call=None, tool_call=None
                )
                return SimpleNamespace(
                    candidates=[
                        SimpleNamespace(finish_reason="STOP", content=SimpleNamespace(parts=[part]))
                    ],
                    usage_metadata=SimpleNamespace(
                        prompt_token_count=9,
                        candidates_token_count=4,
                        total_token_count=13,
                        thoughts_token_count=None,
                        cached_content_token_count=None,
                    ),
                    response_id="resp-fake",
                    model_version="fake-version",
                    prompt_feedback=None,
                )

        class Client:
            def __init__(self, **kwargs):
                fakes.constructed["gemini"].append(kwargs)
                self.models = Models()

        return SimpleNamespace(Client=Client)


@pytest.fixture
def offline_providers(monkeypatch) -> ProviderFakes:
    """Install fake SDK loaders and placeholder keys, and block sockets."""

    def refuse(*_args, **_kwargs):
        raise ConnectionRefusedError("network disabled in offline tests")

    monkeypatch.setattr(socket.socket, "connect", refuse)
    monkeypatch.setattr(socket.socket, "connect_ex", refuse)
    monkeypatch.setattr(socket, "create_connection", refuse)

    fakes = ProviderFakes()
    anthropic_sdk = fakes.anthropic_sdk()
    openai_sdk = fakes.openai_sdk()
    ollama_sdk = fakes.ollama_sdk()
    genai = fakes.genai_module()
    monkeypatch.setattr(anthropic_module, "_load_anthropic_sdk", lambda: anthropic_sdk)
    monkeypatch.setattr(openai_module, "_load_openai_sdk", lambda: openai_sdk)
    monkeypatch.setattr(ollama_module, "_load_ollama_sdk", lambda: ollama_sdk)
    monkeypatch.setattr(gemini_module, "_lazy_import_genai", lambda: genai)
    for name in ("ANTHROPIC_API_KEY", "OPENAI_API_KEY", "GEMINI_API_KEY"):
        monkeypatch.setenv(name, FAKE_PROVIDER_KEY)
    for name in ("OLLAMA_HOST", "OPENAI_BASE_URL", "OPENAI_ORG_ID", "OPENAI_PROJECT_ID", "GOOGLE_API_KEY"):
        monkeypatch.delenv(name, raising=False)
    return fakes
