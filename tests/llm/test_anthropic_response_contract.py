"""Offline contract tests for the Anthropic Messages backend.

No test here makes a network request.  Most tests inject a fake SDK module and
a fake client; the tests that build real SDK exception objects skip cleanly
when the optional ``anthropic`` extra is not installed.  Model ids and API keys
are fictional.
"""

from __future__ import annotations

import subprocess
import sys
import threading
from pathlib import Path
from types import ModuleType, SimpleNamespace

import pytest

from libreevolve.llm import anthropic as backend_module
from libreevolve.llm.anthropic import (
    AnthropicAPIStatusError,
    AnthropicBackend,
    AnthropicBackendError,
    AnthropicCancelledError,
    AnthropicConfigurationError,
    AnthropicConnectionError,
    AnthropicDependencyError,
    AnthropicRateLimitError,
    AnthropicTimeoutError,
    AnthropicUsage,
)
from libreevolve.llm.base import LLMBackend
from libreevolve.llm.ensemble import ProviderResponseError, _provider_failure_category
from libreevolve.llm.provider_metadata import validate_provider_response_metadata

ROOT = Path(__file__).resolve().parents[2]
FAKE_MODEL = "fake-anthropic-model-for-tests"
FAKE_KEY = "sk-ant-fake-test-key-0123456789abcdef"  # pragma: allowlist secret


# ---------------------------------------------------------------------------
# Fakes
# ---------------------------------------------------------------------------


class FakeSDKError(Exception):
    pass


class FakeAPIConnectionError(FakeSDKError):
    pass


class FakeAPITimeoutError(FakeAPIConnectionError):
    pass


class FakeAPIStatusError(FakeSDKError):
    def __init__(self, message, *, status_code, headers=None):
        super().__init__(message)
        self.status_code = status_code
        self.response = SimpleNamespace(headers=headers or {})


class FakeRateLimitError(FakeAPIStatusError):
    def __init__(self, message, *, headers=None):
        super().__init__(message, status_code=429, headers=headers)


def _fake_sdk() -> ModuleType:
    sdk = ModuleType("anthropic")
    sdk.APIConnectionError = FakeAPIConnectionError
    sdk.APITimeoutError = FakeAPITimeoutError
    sdk.APIStatusError = FakeAPIStatusError
    sdk.RateLimitError = FakeRateLimitError
    sdk.constructed = []

    class Anthropic:
        def __init__(self, **kwargs):
            sdk.constructed.append(kwargs)
            self.messages = SimpleNamespace(create=lambda **kw: _message())

    sdk.Anthropic = Anthropic
    return sdk


class FakeClient:
    """Returns (or raises) scripted outcomes and records each request."""

    def __init__(self, *outcomes):
        self.outcomes = list(outcomes) or [_message()]
        self.requests: list[dict] = []
        self.messages = SimpleNamespace(create=self._create)

    def _create(self, **kwargs):
        self.requests.append(kwargs)
        outcome = self.outcomes.pop(0) if len(self.outcomes) > 1 else self.outcomes[0]
        if isinstance(outcome, BaseException):
            raise outcome
        return outcome


def _block(kind, **fields):
    return SimpleNamespace(type=kind, **fields)


def _message(
    *blocks,
    stop_reason="end_turn",
    usage=None,
    msg_type="message",
    role="assistant",
):
    return SimpleNamespace(
        id="msg_fake_0001",
        _request_id="req_fake_0001",
        type=msg_type,
        role=role,
        model=FAKE_MODEL,
        stop_reason=stop_reason,
        content=list(blocks) if blocks else [_block("text", text="def f():\n    return 1\n")],
        usage=usage
        if usage is not None
        else SimpleNamespace(input_tokens=120, output_tokens=30),
    )


@pytest.fixture
def fake_sdk(monkeypatch):
    sdk = _fake_sdk()
    monkeypatch.setattr(backend_module, "_load_anthropic_sdk", lambda: sdk)
    monkeypatch.setenv("ANTHROPIC_API_KEY", FAKE_KEY)
    return sdk


def _backend(client, **kwargs):
    kwargs.setdefault("sleep", lambda _delay: None)
    kwargs.setdefault("seed", 7)
    return AnthropicBackend(FAKE_MODEL, client=client, **kwargs)


# ---------------------------------------------------------------------------
# Protocol, request shape and role separation
# ---------------------------------------------------------------------------


def test_backend_satisfies_llm_backend_protocol(fake_sdk):
    backend = _backend(FakeClient())
    assert isinstance(backend, LLMBackend)
    assert backend.name == f"anthropic/{FAKE_MODEL}"
    assert backend.api_mode == "messages"


def test_model_is_required_and_validated(fake_sdk):
    with pytest.raises(TypeError):
        AnthropicBackend(client=FakeClient())  # type: ignore[call-arg]
    with pytest.raises(ValueError, match="model"):
        AnthropicBackend("bad model id", client=FakeClient())


def test_user_prompt_is_only_user_message_without_roles(fake_sdk):
    client = FakeClient()
    assert _backend(client).generate("Improve the packer.", role="mutation")
    (request,) = client.requests
    assert request == {
        "model": FAKE_MODEL,
        "max_tokens": 4096,
        "messages": [{"role": "user", "content": "Improve the packer."}],
    }


def test_system_and_developer_text_go_to_system_parameter_only(fake_sdk):
    client = FakeClient()
    backend = _backend(
        client,
        prompt_roles={"mutation": {"system": "You edit code.", "developer": "Return a diff."}},
    )
    backend.generate("USER PROMPT", role="mutation")
    request = client.requests[0]
    assert request["system"] == "You edit code.\n\nReturn a diff."
    assert request["messages"] == [{"role": "user", "content": "USER PROMPT"}]
    assert "USER PROMPT" not in request["system"]
    policy = backend.prompt_role_policy_for_role("mutation")
    assert policy["policy"] == "configured_structured_messages"


def test_unmatched_role_sends_no_system_parameter(fake_sdk):
    client = FakeClient()
    _backend(client, prompt_roles={"judge": {"system": "Judge."}}).generate("p", role="mutation")
    assert "system" not in client.requests[0]


def test_request_parameters_are_mapped_to_messages_api_names(fake_sdk):
    client = FakeClient()
    backend = _backend(client, max_tokens=256, temperature=0.2, top_p=0.9, stop="END")
    backend.generate("p")
    request = client.requests[0]
    assert request["max_tokens"] == 256
    assert request["temperature"] == 0.2
    assert request["top_p"] == 0.9
    assert request["stop_sequences"] == ["END"]
    assert backend.request_parameters == {
        "temperature": 0.2,
        "top_p": 0.9,
        "stop_sequences": ["END"],
    }


@pytest.mark.parametrize(
    "kwargs",
    [
        {"temperature": 1.5},
        {"temperature": float("nan")},
        {"top_p": 0.0},
        {"stop": []},
        {"stop": [""]},
        {"max_tokens": 0},
        {"timeout_sec": 0},
        {"timeout_sec": float("inf")},
        {"provider_max_retries": -1},
        {"provider_max_retries": 11},
        {"retry_base_delay_sec": 5.0, "retry_max_delay_sec": 1.0},
        {"api_key_env": "not-an-env-name"},  # pragma: allowlist secret
        {"seed": True},
    ],
)
def test_invalid_configuration_is_rejected(fake_sdk, kwargs):
    with pytest.raises(ValueError):
        _backend(FakeClient(), **kwargs)


def test_empty_prompt_is_rejected_before_any_request(fake_sdk):
    client = FakeClient()
    with pytest.raises(ValueError, match="non-empty"):
        _backend(client).generate("   ")
    assert client.requests == []


# ---------------------------------------------------------------------------
# SDK loading, client construction and API-key handling
# ---------------------------------------------------------------------------


def test_default_client_uses_env_key_timeout_and_disables_sdk_retries(fake_sdk):
    backend = AnthropicBackend(FAKE_MODEL, timeout_sec=12.5)
    assert fake_sdk.constructed == [{"api_key": FAKE_KEY, "timeout": 12.5, "max_retries": 0}]
    assert backend.backend_defaults["timeout_sec"] == 12.5


def test_custom_api_key_env_is_read(fake_sdk, monkeypatch):
    monkeypatch.delenv("ANTHROPIC_API_KEY")
    monkeypatch.setenv("LIBREEVOLVE_FAKE_ANTHROPIC_KEY", FAKE_KEY)
    AnthropicBackend(FAKE_MODEL, api_key_env="LIBREEVOLVE_FAKE_ANTHROPIC_KEY")  # pragma: allowlist secret
    assert fake_sdk.constructed[0]["api_key"] == FAKE_KEY


def test_missing_api_key_raises_typed_configuration_error(fake_sdk, monkeypatch):
    monkeypatch.delenv("ANTHROPIC_API_KEY")
    with pytest.raises(AnthropicConfigurationError, match="ANTHROPIC_API_KEY is not set"):
        AnthropicBackend(FAKE_MODEL)
    assert fake_sdk.constructed == []


def test_missing_sdk_raises_typed_error_with_install_hint(monkeypatch):
    monkeypatch.setitem(sys.modules, "anthropic", None)
    monkeypatch.setenv("ANTHROPIC_API_KEY", FAKE_KEY)
    with pytest.raises(AnthropicDependencyError) as info:
        AnthropicBackend(FAKE_MODEL)
    assert "pip install 'libreevolve[providers]'" in str(info.value)
    assert isinstance(info.value, ImportError)


def test_importing_backend_module_does_not_load_sdk():
    code = (
        "import sys\n"
        "import libreevolve.llm.anthropic\n"
        "assert 'anthropic' not in sys.modules, 'SDK loaded at import'\n"
    )
    subprocess.run([sys.executable, "-c", code], check=True, cwd=ROOT)


def test_repr_and_metadata_never_contain_api_key(fake_sdk):
    client = FakeClient()
    backend = _backend(client)
    backend.generate("p")
    assert FAKE_KEY not in repr(backend)
    assert FAKE_KEY not in str(backend.provider_response_metadata)
    assert FAKE_KEY not in str(backend.backend_defaults)


def test_api_key_is_redacted_from_mapped_errors(fake_sdk):
    leaked = FakeAPIStatusError(
        f"invalid x-api-key {FAKE_KEY} for request", status_code=401
    )
    backend = _backend(FakeClient(leaked))
    with pytest.raises(AnthropicAPIStatusError) as info:
        backend.generate("p")
    message = str(info.value)
    assert FAKE_KEY not in message
    assert "[REDACTED]" in message
    # The SDK exception carries auth headers, so it is deliberately not chained.
    assert info.value.__cause__ is None
    assert info.value.__suppress_context__ is True


# ---------------------------------------------------------------------------
# Retries, backoff and typed errors
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("sdk_error", "typed", "category"),
    [
        (FakeAPITimeoutError("timed out"), AnthropicTimeoutError, "timeout"),
        (FakeRateLimitError("slow down"), AnthropicRateLimitError, "rate_limit"),
        (FakeAPIConnectionError("reset"), AnthropicConnectionError, "transport"),
        (FakeAPIStatusError("overloaded", status_code=529), AnthropicAPIStatusError,
         "provider_server_error"),
        (FakeAPIStatusError("bad gateway", status_code=502), AnthropicAPIStatusError,
         "provider_server_error"),
    ],
)
def test_transient_errors_retry_then_raise_typed_error(fake_sdk, sdk_error, typed, category):
    delays: list[float] = []
    client = FakeClient(sdk_error)
    backend = _backend(client, provider_max_retries=2, sleep=delays.append)
    with pytest.raises(typed) as info:
        backend.generate("p")
    assert len(client.requests) == 3
    assert len(delays) == 2
    assert info.value.retryable is True
    assert _provider_failure_category(info.value) == category
    retry = backend.provider_response_metadata["adapter_retry"]
    assert retry["attempts"] == 3
    assert retry["failed_attempts"] == 3
    assert [f["error_type"] for f in retry["failures"]] == [typed.__name__] * 3


@pytest.mark.parametrize("status", [400, 401, 403, 404, 422])
def test_client_errors_are_not_retried(fake_sdk, status):
    client = FakeClient(FakeAPIStatusError("nope", status_code=status))
    backend = _backend(client, provider_max_retries=3)
    with pytest.raises(AnthropicAPIStatusError) as info:
        backend.generate("p")
    assert len(client.requests) == 1
    assert info.value.status_code == status
    assert info.value.retryable is False
    assert _provider_failure_category(info.value) == "provider_client_error"


def test_unknown_exception_is_wrapped_and_not_retried(fake_sdk):
    client = FakeClient(KeyError("weird"))
    with pytest.raises(AnthropicBackendError) as info:
        _backend(client).generate("p")
    assert info.value.provider_error_type == "KeyError"
    assert len(client.requests) == 1


def test_retry_recovers_and_records_failures(fake_sdk):
    client = FakeClient(FakeRateLimitError("slow"), FakeAPITimeoutError("slow"), _message())
    backend = _backend(client, provider_max_retries=2)
    assert backend.generate("p").startswith("def f()")
    retry = backend.provider_response_metadata["adapter_retry"]
    assert retry["attempts"] == 3
    assert retry["failed_attempts"] == 2
    assert [f["attempt"] for f in retry["failures"]] == [0, 1]


def test_zero_retries_makes_exactly_one_attempt(fake_sdk):
    client = FakeClient(FakeAPIConnectionError("down"))
    with pytest.raises(AnthropicConnectionError):
        _backend(client, provider_max_retries=0).generate("p")
    assert len(client.requests) == 1


def test_backoff_is_full_jitter_capped_and_seed_deterministic(fake_sdk):
    def delays_for(seed):
        recorded: list[float] = []
        backend = _backend(
            FakeClient(FakeAPIConnectionError("down")),
            provider_max_retries=5,
            retry_base_delay_sec=1.0,
            retry_max_delay_sec=4.0,
            seed=seed,
            sleep=recorded.append,
        )
        with pytest.raises(AnthropicConnectionError):
            backend.generate("p")
        return recorded

    first = delays_for(11)
    assert first == delays_for(11)
    assert first != delays_for(12)
    ceilings = [1.0, 2.0, 4.0, 4.0, 4.0]
    assert len(first) == len(ceilings)
    for delay, ceiling in zip(first, ceilings):
        assert 0.0 <= delay <= ceiling


def test_retry_after_header_is_honoured_but_bounded(fake_sdk):
    recorded: list[float] = []
    client = FakeClient(
        FakeRateLimitError("slow", headers={"retry-after": "2.5"}),
        FakeRateLimitError("slow", headers={"retry-after": "999"}),
        _message(),
    )
    backend = _backend(
        client,
        provider_max_retries=2,
        retry_base_delay_sec=0.0,
        retry_max_delay_sec=10.0,
        sleep=recorded.append,
    )
    backend.generate("p")
    assert recorded == [2.5, 10.0]


def test_backoff_does_not_reseed_global_random(fake_sdk):
    import random

    random.seed(1234)
    expected = random.random()
    random.seed(1234)
    backend = _backend(FakeClient(FakeAPIConnectionError("x"), _message()), seed=1)
    backend.generate("p")
    assert random.random() == expected


def test_cancelled_event_prevents_request(fake_sdk):
    client = FakeClient()
    event = threading.Event()
    event.set()
    with pytest.raises(AnthropicCancelledError):
        _backend(client).generate_cancellable("p", cancel_event=event, role="mutation")
    assert client.requests == []


def test_cancellation_during_backoff_stops_further_attempts(fake_sdk):
    event = threading.Event()
    client = FakeClient(FakeAPIConnectionError("down"))
    backend = _backend(client, provider_max_retries=3, sleep=lambda _d: event.set())
    with pytest.raises(AnthropicCancelledError):
        backend.generate_cancellable("p", cancel_event=event)
    assert len(client.requests) == 1
    assert backend.provider_response_metadata["adapter_retry"]["failed_attempts"] == 1


def test_cancellable_backoff_waits_on_event_without_sleep_override(fake_sdk):
    event = threading.Event()
    client = FakeClient(FakeAPIConnectionError("down"), _message())
    backend = AnthropicBackend(
        FAKE_MODEL,
        client=client,
        retry_base_delay_sec=0.0,
        retry_max_delay_sec=0.0,
    )
    assert backend.generate_cancellable("p", cancel_event=event)
    assert len(client.requests) == 2


# ---------------------------------------------------------------------------
# Response extraction contract
# ---------------------------------------------------------------------------


def test_text_blocks_concatenate_in_order_and_thinking_is_omitted(fake_sdk):
    message = _message(
        _block("thinking", thinking="private reasoning"),
        _block("text", text="part one, "),
        _block("redacted_thinking", data="opaque"),
        _block("text", text="part two"),
    )
    backend = _backend(FakeClient(message))
    assert backend.generate("p") == "part one, part two"
    meta = backend.provider_response_metadata
    items = {item["key"]: item["value"] for item in meta["provider_diagnostics"]["items"]}
    assert items["text_block_count"] == 2
    assert items["thinking_block_count"] == 2
    assert items["extraction_outcome"] == "accepted"
    assert "private reasoning" not in str(meta)


@pytest.mark.parametrize(
    ("message", "category"),
    [
        (_message(_block("text", text="x"), stop_reason="max_tokens"), "incomplete"),
        (_message(_block("text", text="x"), stop_reason="pause_turn"), "incomplete"),
        (_message(_block("text", text="x"), stop_reason=None), "incomplete"),
        (_message(_block("text", text="x"), stop_reason="brand_new_reason"),
         "unsupported_completion_state"),
        (_message(_block("tool_use", id="t", name="n", input={}), stop_reason="tool_use"),
         "tool_call_only"),
        (_message(_block("text", text="x"), _block("tool_use", id="t", name="n", input={})),
         "mixed_content"),
        (_message(_block("refusal")), "refusal"),
        (_message(_block("text", text="x"), stop_reason="refusal"), "mixed_content"),
        (_message(_block("image")), "non_text"),
        (_message(_block("text", text="x"), _block("mystery")), "mixed_content"),
        (_message(_block("text", text=None)), "non_text"),
        (_message(_block("text", text="x"), msg_type="error"), "non_text"),
        (_message(_block("text", text="x"), role="user"), "non_text"),
        (_message(_block("text", text="   ")), "empty_text"),
    ],
)
def test_ineligible_responses_raise_provider_response_error(fake_sdk, message, category):
    client = FakeClient(message)
    backend = _backend(client, provider_max_retries=2)
    with pytest.raises(ProviderResponseError) as info:
        backend.generate("p")
    assert info.value.category == category
    assert info.value.source == "Anthropic Messages"
    assert _provider_failure_category(info.value) == "provider_response"
    # Response-shape failures are not transport faults: no adapter retry.
    assert len(client.requests) == 1
    # Telemetry is still recorded for the rejected response.
    assert backend.provider_response_metadata["adapter_retry"]["attempts"] == 1
    assert backend.provider_response_metadata["response_id"] == "msg_fake_0001"


def test_empty_content_list_is_non_text(fake_sdk):
    message = _message()
    message.content = []
    with pytest.raises(ProviderResponseError) as info:
        _backend(FakeClient(message)).generate("p")
    assert info.value.category == "non_text"


# ---------------------------------------------------------------------------
# Usage telemetry
# ---------------------------------------------------------------------------


def test_usage_telemetry_is_structured_and_schema_valid(fake_sdk):
    usage = SimpleNamespace(
        input_tokens=1000,
        output_tokens=250,
        cache_creation_input_tokens=40,
        cache_read_input_tokens=600,
    )
    backend = _backend(FakeClient(_message(usage=usage)))
    backend.generate("p")
    meta = backend.provider_response_metadata
    assert validate_provider_response_metadata(meta) == meta
    assert meta["usage"] == {"input_tokens": 1000, "output_tokens": 250, "total_tokens": 1250}
    assert meta["finish_reason"] == "end_turn"
    assert meta["request_id"] == "req_fake_0001"
    assert meta["response_id"] == "msg_fake_0001"
    items = {item["key"]: item["value"] for item in meta["provider_diagnostics"]["items"]}
    assert items["cache_creation_input_tokens"] == 40
    assert items["cache_read_input_tokens"] == 600
    assert backend.last_usage == AnthropicUsage(1000, 250, 40, 600)
    assert backend.last_usage.total_tokens == 1250


def test_malformed_usage_values_are_dropped(fake_sdk):
    usage = SimpleNamespace(input_tokens=-1, output_tokens=True)
    backend = _backend(FakeClient(_message(usage=usage)))
    backend.generate("p")
    assert backend.provider_response_metadata.get("usage") is None
    assert backend.last_usage == AnthropicUsage()
    assert backend.last_usage.total_tokens is None


def test_partial_usage_omits_total(fake_sdk):
    backend = _backend(FakeClient(_message(usage=SimpleNamespace(input_tokens=9))))
    backend.generate("p")
    assert backend.provider_response_metadata["usage"] == {"input_tokens": 9}


def test_metadata_resets_between_calls(fake_sdk):
    client = FakeClient(_message(), FakeAPIStatusError("bad", status_code=400))
    backend = _backend(client)
    backend.generate("p")
    assert "usage" in backend.provider_response_metadata
    with pytest.raises(AnthropicAPIStatusError):
        backend.generate("p")
    assert "usage" not in backend.provider_response_metadata
    assert backend.last_usage is None


# ---------------------------------------------------------------------------
# Real SDK exception mapping (skipped without the optional extra)
# ---------------------------------------------------------------------------


def _real_sdk_errors():
    sdk = pytest.importorskip("anthropic")
    http = None
    for name in ("httpx2", "httpx"):
        try:
            http = __import__(name)
            break
        except ImportError:
            continue
    if http is None:
        pytest.skip("no HTTP library available to build SDK exceptions")
    request = http.Request("POST", "https://api.invalid/v1/messages")

    def status(cls, code):
        return cls("fake", response=http.Response(code, request=request), body=None)

    return sdk, {
        "timeout": sdk.APITimeoutError(request=request),
        "connection": sdk.APIConnectionError(request=request),
        "rate_limit": status(sdk.RateLimitError, 429),
        "server": status(sdk.InternalServerError, 500),
        "auth": status(sdk.AuthenticationError, 401),
    }


@pytest.mark.parametrize(
    ("key", "typed", "attempts"),
    [
        ("timeout", AnthropicTimeoutError, 2),
        ("connection", AnthropicConnectionError, 2),
        ("rate_limit", AnthropicRateLimitError, 2),
        ("server", AnthropicAPIStatusError, 2),
        ("auth", AnthropicAPIStatusError, 1),
    ],
)
def test_real_sdk_exceptions_map_to_typed_errors(monkeypatch, key, typed, attempts):
    sdk, errors = _real_sdk_errors()
    monkeypatch.setattr(backend_module, "_load_anthropic_sdk", lambda: sdk)
    monkeypatch.setenv("ANTHROPIC_API_KEY", FAKE_KEY)
    client = FakeClient(errors[key])
    backend = _backend(client, provider_max_retries=1)
    with pytest.raises(typed):
        backend.generate("p")
    assert len(client.requests) == attempts


def test_real_sdk_client_constructs_offline(monkeypatch):
    pytest.importorskip("anthropic")
    monkeypatch.setenv("ANTHROPIC_API_KEY", FAKE_KEY)
    backend = AnthropicBackend(FAKE_MODEL, timeout_sec=5.0)
    assert backend.name == f"anthropic/{FAKE_MODEL}"
    assert FAKE_KEY not in repr(backend)
