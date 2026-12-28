"""Offline response-contract tests for the OpenAI-compatible backend.

No test here touches the network: an autouse fixture makes any socket
connection attempt fail, clients are fakes, and SDK exception classes are
only instantiated locally when the optional ``openai`` package is present.
"""

from __future__ import annotations

import importlib.util
import random
import socket
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from libreevolve.llm.base import LLMBackend
from libreevolve.llm.ensemble import ProviderResponseError
from libreevolve.llm.openai import (
    OpenAIBackend,
    OpenAIBackendError,
    OpenAIConnectionError,
    OpenAIProviderError,
    OpenAIRateLimitError,
    OpenAISDKUnavailableError,
    OpenAIStatusError,
    OpenAITimeoutError,
    OpenAITokenUsage,
)
from libreevolve.llm.openai_compat import (
    OpenAIConfigurationError,
    normalize_openai_api_mode,
    resolve_openai_api_mode,
    resolve_openai_client_settings,
    validate_openai_api_mode,
    validate_openai_reasoning_effort,
    validate_openai_sampling_parameters,
)
from libreevolve.llm.provider_metadata import validate_provider_response_metadata

ROOT = Path(__file__).resolve().parents[2]
FAKE_KEY = "sk-test-fake-0123456789abcdefghij"  # pragma: allowlist secret
ENV = {"OPENAI_API_KEY": FAKE_KEY}


def _sdk_available() -> bool:
    try:
        return importlib.util.find_spec("openai") is not None
    except (ImportError, ValueError):
        return False


HAS_OPENAI_SDK = _sdk_available()


@pytest.fixture(autouse=True)
def _no_network(monkeypatch):
    def refuse(*args, **kwargs):
        raise AssertionError("network access attempted in an offline test")

    monkeypatch.setattr(socket.socket, "connect", refuse)
    monkeypatch.setattr(socket, "create_connection", refuse)


# ---------------------------------------------------------------------------
# Fakes


class FakeEndpoint:
    def __init__(self, outcomes):
        self.outcomes = list(outcomes)
        self.calls: list[dict] = []

    def create(self, **payload):
        self.calls.append(payload)
        outcome = self.outcomes.pop(0)
        if isinstance(outcome, BaseException):
            raise outcome
        return outcome


class FakeClient:
    def __init__(self, *, chat=(), responses=()):
        self.chat = SimpleNamespace(completions=FakeEndpoint(chat))
        self.responses = FakeEndpoint(responses)


def chat_response(content="patched code", *, finish_reason="stop", refusal=None,
                  tool_calls=None, usage=True):
    message = SimpleNamespace(content=content, refusal=refusal, tool_calls=tool_calls)
    return SimpleNamespace(
        id="chatcmpl-1",
        _request_id="req_1",
        choices=[SimpleNamespace(message=message, finish_reason=finish_reason)],
        usage=SimpleNamespace(
            prompt_tokens=11,
            completion_tokens=7,
            total_tokens=18,
            prompt_tokens_details=SimpleNamespace(cached_tokens=3),
            completion_tokens_details=SimpleNamespace(reasoning_tokens=0),
        ) if usage else None,
        system_fingerprint="fp_1",
        service_tier="default",
    )


def text_part(text):
    return SimpleNamespace(type="output_text", text=text)


def message_item(*parts, status="completed", role="assistant"):
    return SimpleNamespace(type="message", role=role, status=status, content=list(parts))


def responses_response(*items, status="completed", incomplete_details=None):
    return SimpleNamespace(
        id="resp_1",
        _request_id="req_2",
        status=status,
        incomplete_details=incomplete_details,
        output=list(items),
        usage=SimpleNamespace(
            input_tokens=20,
            output_tokens=30,
            total_tokens=50,
            input_tokens_details=SimpleNamespace(cached_tokens=0),
            output_tokens_details=SimpleNamespace(reasoning_tokens=12),
        ),
    )


class StatusError(Exception):
    def __init__(self, status_code, message="boom", headers=None):
        super().__init__(message)
        self.status_code = status_code
        self.headers = headers or {}


def make_backend(client, sleeps=None, **kwargs):
    kwargs.setdefault("environ", ENV)
    return OpenAIBackend(
        client=client,
        sleep=(sleeps.append if sleeps is not None else (lambda _s: None)),
        rng=random.Random(0),
        **kwargs,
    )


# ---------------------------------------------------------------------------
# Configuration and credentials


def test_missing_api_key_fails_cleanly_without_network():
    with pytest.raises(OpenAIConfigurationError, match="OPENAI_API_KEY"):
        OpenAIBackend(environ={})


def test_missing_custom_key_env_names_variable():
    with pytest.raises(OpenAIConfigurationError, match="LOCAL_LLM_KEY"):
        OpenAIBackend(environ=ENV, api_key_env="LOCAL_LLM_KEY", client=FakeClient())


def test_key_is_read_from_env_only_and_never_repr():
    settings = resolve_openai_client_settings(environ=ENV)
    assert settings.api_key == FAKE_KEY
    assert FAKE_KEY not in repr(settings)
    backend = make_backend(FakeClient())
    assert FAKE_KEY not in repr(backend)
    assert FAKE_KEY not in str(backend.client_context)
    assert FAKE_KEY not in str(backend.backend_defaults)
    with pytest.raises(TypeError):
        OpenAIBackend(api_key=FAKE_KEY)  # type: ignore[call-arg]


def test_base_url_from_env_for_compatible_servers():
    env = {**ENV, "OPENAI_BASE_URL": "http://localhost:8000/v1"}
    backend = make_backend(FakeClient(), environ=env, model="my-local-model")
    assert backend.client_context == {"base_url": "http://localhost:8000/v1"}
    explicit = make_backend(FakeClient(), environ=env, base_url="https://llm.example.test/v1")
    assert explicit.client_context["base_url"] == "https://llm.example.test/v1"


def test_base_url_with_credentials_is_rejected():
    env = {**ENV, "OPENAI_BASE_URL": "https://user:pw@example.test/v1"}  # pragma: allowlist secret
    with pytest.raises(OpenAIConfigurationError, match="base_url"):
        make_backend(FakeClient(), environ=env)


def test_api_mode_policy_and_aliases():
    assert normalize_openai_api_mode("chat") == "chat_completions"
    assert normalize_openai_api_mode(None) == "auto"
    assert resolve_openai_api_mode("auto") == "chat_completions"
    assert resolve_openai_api_mode("auto", reasoning_effort="high") == "responses"
    assert resolve_openai_api_mode("responses") == "responses"
    with pytest.raises(ValueError, match="cannot be used with reasoning_effort"):
        validate_openai_api_mode("chat", reasoning_effort="low")
    with pytest.raises(ValueError, match="api_mode must be one of"):
        normalize_openai_api_mode("completions")


@pytest.mark.parametrize(
    ("effort", "model", "message"),
    [
        ("extreme", "gpt-5", "must be one of"),
        ("medium", "gpt-5-pro", "must be high"),
        ("minimal", "gpt-5.1", "gpt-5.1 models"),
        ("none", "gpt-5", "requires gpt-5.1"),
        ("none", "o3-mini", "requires gpt-5.1"),
        ("xhigh", "gpt-5.1", "gpt-5.1 models"),
        ("xhigh", "gpt-5", "eligible OpenAI models"),
    ],
)
def test_reasoning_effort_rejections(effort, model, message):
    with pytest.raises(ValueError, match=message):
        validate_openai_reasoning_effort(effort, model=model)


@pytest.mark.parametrize(
    ("effort", "model"),
    [
        (None, "gpt-4o"),
        ("high", "gpt-5-pro"),
        ("none", "gpt-5.1"),
        ("xhigh", "gpt-5.1-codex-max"),
        ("xhigh", "gpt-5.2"),
        ("minimal", "gpt-5-mini"),
        ("medium", "some-compatible-model"),
    ],
)
def test_reasoning_effort_acceptances(effort, model):
    assert validate_openai_reasoning_effort(effort, model=model) == effort


def test_sampling_parameters_validated_per_mode():
    assert validate_openai_sampling_parameters(
        api_mode="chat_completions", temperature=0.2, stop="END", seed=7
    ) == {"temperature": 0.2, "stop": ["END"], "seed": 7}
    with pytest.raises(ValueError, match="stop is not supported"):
        validate_openai_sampling_parameters(api_mode="responses", stop="END")
    with pytest.raises(ValueError, match="seed is not supported"):
        validate_openai_sampling_parameters(api_mode="responses", seed=1)
    with pytest.raises(ValueError, match="temperature"):
        validate_openai_sampling_parameters(api_mode="chat_completions", temperature=3)
    with pytest.raises(ValueError, match="top_p"):
        validate_openai_sampling_parameters(api_mode="chat_completions", top_p=0)
    with pytest.raises(ValueError, match="at most 4"):
        validate_openai_sampling_parameters(api_mode="chat_completions", stop=list("abcde"))


def test_constructor_rejects_invalid_values():
    with pytest.raises(ValueError, match="timeout_sec"):
        make_backend(FakeClient(), timeout_sec=0)
    with pytest.raises(ValueError, match="provider_max_retries"):
        make_backend(FakeClient(), provider_max_retries=-1)
    with pytest.raises(ValueError, match="max_tokens"):
        make_backend(FakeClient(), max_tokens=0)
    with pytest.raises(ValueError, match="model"):
        make_backend(FakeClient(), model="bad model")


# ---------------------------------------------------------------------------
# Chat Completions contract


def test_backend_satisfies_protocol_and_chat_payload():
    client = FakeClient(chat=[chat_response()])
    backend = make_backend(client, temperature=0.5, system_prompt="You edit code.")
    assert isinstance(backend, LLMBackend)
    assert backend.name == "openai/gpt-4o"
    assert backend.api_mode == "chat_completions"
    assert backend.generate("fix it") == "patched code"
    (payload,) = client.chat.completions.calls
    assert payload == {
        "model": "gpt-4o",
        "messages": [
            {"role": "system", "content": "You edit code."},
            {"role": "user", "content": "fix it"},
        ],
        "max_completion_tokens": 4096,
        "temperature": 0.5,
    }


def test_chat_usage_and_metadata_telemetry():
    backend = make_backend(FakeClient(chat=[chat_response()]))
    backend.generate("prompt")
    assert backend.last_usage == OpenAITokenUsage(11, 7, 18, cached_input_tokens=3,
                                                  reasoning_tokens=0)
    metadata = backend.provider_response_metadata
    assert validate_provider_response_metadata(metadata) == metadata
    assert metadata["usage"] == {"input_tokens": 11, "output_tokens": 7, "total_tokens": 18}
    assert metadata["finish_reason"] == "stop"
    assert metadata["request_id"] == "req_1"
    assert metadata["response_id"] == "chatcmpl-1"
    assert metadata["adapter_retry"]["attempts"] == 1
    assert metadata["adapter_retry"]["failed_attempts"] == 0
    keys = {item["key"] for item in metadata["provider_diagnostics"]["items"]}
    assert {"system_fingerprint", "cached_input_tokens"} <= keys


def test_chat_role_policy_and_system_kwarg():
    client = FakeClient(chat=[chat_response(), chat_response()])
    backend = make_backend(
        client,
        prompt_roles={"mutation": {"system": "sys", "developer": "dev"}},
    )
    backend.generate("p")
    backend.generate("p", system="override", role="judge")
    first, second = client.chat.completions.calls
    assert [m["role"] for m in first["messages"]] == ["system", "system", "user"]
    assert [m["content"] for m in first["messages"]] == ["sys", "dev", "p"]
    assert second["messages"] == [
        {"role": "system", "content": "override"},
        {"role": "user", "content": "p"},
    ]
    assert backend.prompt_role_policy_for_role("mutation")["message_roles"] == [
        "system", "developer", "user",
    ]


@pytest.mark.parametrize(
    ("response", "category"),
    [
        (chat_response(None, refusal="I can't help"), "refusal"),
        (chat_response("x", finish_reason="content_filter"), "refusal"),
        (chat_response(None, tool_calls=[{"id": "t"}]), "tool_call_only"),
        (chat_response("half", finish_reason="length"), "incomplete"),
        (chat_response("   "), "empty_text"),
        (chat_response(None), "non_text"),
        (SimpleNamespace(choices=[], usage=None), "empty_response"),
    ],
)
def test_chat_rejects_unusable_output_without_retrying(response, category):
    client = FakeClient(chat=[response])
    backend = make_backend(client, provider_max_retries=3)
    with pytest.raises(ProviderResponseError) as info:
        backend.generate("prompt")
    assert info.value.category == category
    assert len(client.chat.completions.calls) == 1
    assert backend.provider_response_metadata["adapter_retry"]["failed_attempts"] == 1


# ---------------------------------------------------------------------------
# Responses contract


def test_reasoning_effort_selects_responses_payload():
    client = FakeClient(responses=[responses_response(
        SimpleNamespace(type="reasoning"),
        message_item(text_part("a"), text_part("b")),
    )])
    backend = make_backend(
        client, model="gpt-5.2", reasoning_effort="high",
        prompt_roles={"mutation": {"developer": "be terse"}},
    )
    assert backend.api_mode == "responses"
    assert backend.backend_defaults["api_mode_policy"] == "auto"
    assert backend.generate("prompt") == "ab"
    (payload,) = client.responses.calls
    assert payload == {
        "model": "gpt-5.2",
        "input": [
            {"role": "developer", "content": "be terse"},
            {"role": "user", "content": "prompt"},
        ],
        "max_output_tokens": 4096,
        "reasoning": {"effort": "high"},
    }
    assert backend.last_usage.reasoning_tokens == 12
    assert backend.provider_response_metadata["usage"]["total_tokens"] == 50


@pytest.mark.parametrize(
    ("response", "category"),
    [
        (responses_response(status="incomplete",
                            incomplete_details=SimpleNamespace(reason="max_output_tokens")),
         "incomplete"),
        (responses_response(message_item(text_part("x")), status="weird"),
         "unsupported_completion_state"),
        (responses_response(message_item(text_part("x"), status="in_progress")), "incomplete"),
        (responses_response(message_item(SimpleNamespace(type="refusal", refusal="no"))),
         "refusal"),
        (responses_response(SimpleNamespace(type="function_call")), "tool_call_only"),
        (responses_response(message_item(text_part("x")), SimpleNamespace(type="web_search_call")),
         "mixed_content"),
        (responses_response(message_item(SimpleNamespace(type="output_text", text=None))),
         "non_text"),
        (responses_response(), "empty_text"),
    ],
)
def test_responses_rejects_unusable_output(response, category):
    backend = make_backend(FakeClient(responses=[response]), api_mode="responses")
    with pytest.raises(ProviderResponseError) as info:
        backend.generate("prompt")
    assert info.value.category == category


def test_responses_mode_rejects_chat_only_parameters():
    with pytest.raises(ValueError, match="stop"):
        make_backend(FakeClient(), api_mode="responses", stop="x")


# ---------------------------------------------------------------------------
# Retries, typed errors, redaction


def test_transient_errors_retry_with_bounded_jittered_backoff():
    sleeps: list[float] = []
    client = FakeClient(chat=[
        StatusError(503), StatusError(429, headers={"retry-after": "4"}), chat_response(),
    ])
    backend = make_backend(client, sleeps, provider_max_retries=2, retry_base_delay_sec=1.0,
                           retry_max_delay_sec=8.0)
    assert backend.generate("prompt") == "patched code"
    assert len(sleeps) == 2
    assert 0.0 <= sleeps[0] <= 1.0
    assert 4.0 <= sleeps[1] <= 8.0  # Retry-After honoured, capped by max delay
    retry = backend.provider_response_metadata["adapter_retry"]
    assert retry["attempts"] == 3
    assert [f["error_type"] for f in retry["failures"]] == [
        "OpenAIStatusError", "OpenAIRateLimitError",
    ]


def test_retries_exhausted_raise_typed_error():
    client = FakeClient(chat=[TimeoutError("slow")] * 3)
    backend = make_backend(client, provider_max_retries=2)
    with pytest.raises(OpenAITimeoutError) as info:
        backend.generate("prompt")
    assert isinstance(info.value, (OpenAIProviderError, OpenAIBackendError, TimeoutError))
    assert info.value.attempts == 3
    assert info.value.__cause__ is None
    assert len(client.chat.completions.calls) == 3


@pytest.mark.parametrize("status", [400, 401, 403, 404, 422])
def test_client_errors_are_not_retried(status):
    client = FakeClient(chat=[StatusError(status)])
    backend = make_backend(client, provider_max_retries=3)
    with pytest.raises(OpenAIStatusError) as info:
        backend.generate("prompt")
    assert info.value.status_code == status
    assert info.value.retryable is False
    assert len(client.chat.completions.calls) == 1


def test_connection_errors_map_to_typed_connection_error():
    client = FakeClient(chat=[ConnectionResetError("reset")])
    backend = make_backend(client, provider_max_retries=0)
    with pytest.raises(OpenAIConnectionError):
        backend.generate("prompt")


def test_programming_errors_propagate_unchanged():
    client = FakeClient(chat=[KeyError("bug")])
    backend = make_backend(client, provider_max_retries=3)
    with pytest.raises(KeyError):
        backend.generate("prompt")
    assert len(client.chat.completions.calls) == 1


def test_api_key_is_redacted_from_errors():
    leaky = StatusError(401, f"Incorrect API key provided: {FAKE_KEY}")
    backend = make_backend(FakeClient(chat=[leaky]))
    with pytest.raises(OpenAIStatusError) as info:
        backend.generate("prompt")
    assert FAKE_KEY not in str(info.value)
    assert "[REDACTED]" in str(info.value)
    assert FAKE_KEY not in str(backend.provider_response_metadata)


def test_custom_key_value_without_known_prefix_is_redacted():
    secret = "plainsecretvalue42"  # pragma: allowlist secret
    leaky = StatusError(500, f"upstream echoed {secret}")
    backend = make_backend(FakeClient(chat=[leaky]), environ={"LOCAL_KEY": secret},
                           api_key_env="LOCAL_KEY", provider_max_retries=0)  # pragma: allowlist secret
    with pytest.raises(OpenAIStatusError) as info:
        backend.generate("prompt")
    assert secret not in str(info.value)


# ---------------------------------------------------------------------------
# Real SDK integration (offline): client construction and exception mapping


@pytest.mark.parametrize(
    "key_name, field, credential, override",
    [
        ("OPENAI_ORG_ID", "organization", "sk-fixture123", "org-public"),
        ("OPENAI_PROJECT_ID", "project", "sk-fixture123", "project-public"),
        ("OPENAI_BASE_URL", "base_url", "https://example.com/v1?secret=fixture", "https://example.org/v1"),
    ],
)
@pytest.mark.skipif(not HAS_OPENAI_SDK, reason="optional openai SDK not installed")
def test_real_sdk_rejects_credential_environment_collisions(monkeypatch, key_name, field, credential, override):
    for name in ("OPENAI_ORG_ID", "OPENAI_PROJECT_ID", "OPENAI_BASE_URL"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv(key_name, credential)
    with pytest.raises(OpenAIConfigurationError, match=key_name) as exc:
        OpenAIBackend(api_key_env=key_name)
    assert credential not in str(exc.value)
    backend = OpenAIBackend(api_key_env=key_name, **{field: override})
    assert str(getattr(backend._client, field)).rstrip("/") == override.rstrip("/")
    assert backend._client_context[field] == override


@pytest.mark.skipif(not HAS_OPENAI_SDK, reason="optional openai SDK not installed")
def test_real_sdk_client_is_built_lazily_without_sdk_retries():
    backend = OpenAIBackend(environ={**ENV, "OPENAI_BASE_URL": "http://127.0.0.1:9/v1"},
                            timeout_sec=5)
    client = backend._client
    assert client.max_retries == 0
    assert str(client.base_url).startswith("http://127.0.0.1:9/v1")
    assert client.timeout == 5.0


@pytest.mark.skipif(not HAS_OPENAI_SDK, reason="optional openai SDK not installed")
def test_real_sdk_exceptions_map_to_typed_errors():
    import httpx
    import openai

    request = httpx.Request("POST", "http://127.0.0.1:9/v1/chat/completions")
    rate_limited = openai.RateLimitError(
        "slow down",
        response=httpx.Response(429, request=request, headers={"retry-after": "0"}),
        body=None,
    )
    server = openai.InternalServerError(
        "oops", response=httpx.Response(500, request=request), body=None
    )
    auth = openai.AuthenticationError(
        f"bad key {FAKE_KEY}", response=httpx.Response(401, request=request), body=None
    )
    cases = [
        (openai.APITimeoutError(request=request), OpenAITimeoutError),
        (openai.APIConnectionError(request=request), OpenAIConnectionError),
        (rate_limited, OpenAIRateLimitError),
        (server, OpenAIStatusError),
        (auth, OpenAIStatusError),
    ]
    for exc, expected in cases:
        backend = make_backend(FakeClient(chat=[exc]), provider_max_retries=0)
        with pytest.raises(expected) as info:
            backend.generate("prompt")
        assert info.value.sdk_error_type == type(exc).__name__
        assert FAKE_KEY not in str(info.value)


def test_missing_sdk_raises_actionable_typed_error(monkeypatch):
    import importlib as importlib_module

    real_import = importlib_module.import_module

    def fake_import(name, *args, **kwargs):
        if name == "openai":
            raise ModuleNotFoundError("No module named 'openai'")
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr("libreevolve.llm.openai.importlib.import_module", fake_import)
    with pytest.raises(OpenAISDKUnavailableError, match=r"libreevolve\[providers\]") as info:
        OpenAIBackend(environ=ENV)
    assert isinstance(info.value, ImportError)


def test_importing_backend_modules_does_not_load_sdk():
    code = (
        "import sys\n"
        "import libreevolve.llm.openai, libreevolve.llm.openai_compat\n"
        "assert 'openai' not in sys.modules, 'openai SDK loaded at import'\n"
    )
    subprocess.run([sys.executable, "-c", code], check=True, cwd=ROOT)


def test_ensemble_records_usage_and_context_from_openai_backend():
    from libreevolve.llm.ensemble import LLMEnsemble

    backend = make_backend(FakeClient(chat=[chat_response()]),
                           base_url="https://llm.example.test/v1")
    ensemble = LLMEnsemble([backend])
    assert ensemble.generate("hello") == ("patched code", 0)
    record = list(ensemble.call_history)[-1]
    assert record["usage"] == {"input_tokens": 11, "output_tokens": 7, "total_tokens": 18}
    assert record["api_mode"] == "chat_completions"
    assert record["client_context"] == {"base_url": "https://llm.example.test/v1"}
    assert FAKE_KEY not in repr(record)
