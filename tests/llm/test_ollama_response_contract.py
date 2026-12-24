"""Offline response-contract tests for the Ollama backend.

No test starts or contacts an Ollama server: sockets are blocked for the
whole module and the chat client is a local fake unless a test explicitly
exercises the real SDK client against the blocked socket layer.
"""

from __future__ import annotations

import socket
import subprocess
import sys
import threading
from pathlib import Path
from types import SimpleNamespace

import pytest

from libreevolve.llm.base import LLMBackend
from libreevolve.llm.ensemble import LLMEnsemble, ProviderResponseError
from libreevolve.llm.ollama import (
    DEFAULT_OLLAMA_HOST,
    OLLAMA_INSTALL_HINT,
    OllamaBackend,
    OllamaCallCancelledError,
    OllamaConfigurationError,
    OllamaModelNotFoundError,
    OllamaRequestError,
    OllamaSDKUnavailableError,
    OllamaServerUnreachableError,
    OllamaTimeoutError,
    resolve_ollama_host,
)
from libreevolve.llm.provider_metadata import validate_provider_response_metadata

ROOT = Path(__file__).resolve().parents[2]
FAKE_TOKEN = "fake-proxy-token-0123456789abcdef"  # pragma: allowlist secret


@pytest.fixture(autouse=True)
def _block_sockets(monkeypatch):
    def refuse(*_args, **_kwargs):
        raise ConnectionRefusedError("network disabled in offline tests")

    monkeypatch.setattr(socket.socket, "connect", refuse)
    monkeypatch.setattr(socket.socket, "connect_ex", refuse)
    monkeypatch.setattr(socket, "create_connection", refuse)


def _response(content="def f():\n    return 1\n", **overrides):
    payload = {
        "model": "llama3.1",
        "created_at": "2026-01-01T00:00:00Z",
        "message": {"role": "assistant", "content": content},
        "done": True,
        "done_reason": "stop",
        "total_duration": 5_000,
        "load_duration": 1_000,
        "prompt_eval_count": 12,
        "prompt_eval_duration": 2_000,
        "eval_count": 7,
        "eval_duration": 3_000,
    }
    payload.update(overrides)
    return payload


class FakeClient:
    def __init__(self, *outcomes):
        self.outcomes = list(outcomes)
        self.calls: list[dict] = []

    def chat(self, **kwargs):
        self.calls.append(kwargs)
        outcome = self.outcomes.pop(0)
        if isinstance(outcome, BaseException):
            raise outcome
        return outcome


def _backend(*outcomes, **kwargs):
    kwargs.setdefault("environ", {})
    kwargs.setdefault("retry_backoff_sec", 0.0)
    client = FakeClient(*outcomes)
    return OllamaBackend(client=client, **kwargs), client


# -- host resolution -------------------------------------------------------


def test_default_host_is_local_and_matches_env_example():
    assert DEFAULT_OLLAMA_HOST == "http://localhost:11434"
    assert resolve_ollama_host(environ={}) == DEFAULT_OLLAMA_HOST
    env_lines = (ROOT / ".env.example").read_text(encoding="utf-8").splitlines()
    assert f"OLLAMA_HOST={DEFAULT_OLLAMA_HOST}" in env_lines


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("localhost", "http://localhost:11434"),
        ("127.0.0.1:11500", "http://127.0.0.1:11500"),
        ("http://gpu-box.test", "http://gpu-box.test:80"),
        ("https://ollama.example.test/proxy/", "https://ollama.example.test:443/proxy"),
        ("[::1]", "http://[::1]:11434"),
        ("  http://localhost:11434/  ", "http://localhost:11434"),
    ],
)
def test_host_normalisation_follows_ollama_sdk_convention(raw, expected):
    assert resolve_ollama_host(raw, environ={}) == expected


def test_env_var_is_used_and_argument_wins():
    env = {"OLLAMA_HOST": "gpu-box.test:9999"}
    assert resolve_ollama_host(environ=env) == "http://gpu-box.test:9999"
    assert resolve_ollama_host("localhost", environ=env) == "http://localhost:11434"
    backend, _ = _backend(environ=env)
    assert backend.host == "http://gpu-box.test:9999"
    assert backend.client_context == {"host": "http://gpu-box.test:9999"}


def test_blank_env_var_falls_back_to_default():
    assert resolve_ollama_host(environ={"OLLAMA_HOST": "   "}) == DEFAULT_OLLAMA_HOST


@pytest.mark.parametrize(
    "raw",
    ["ftp://host", "http://host:99999", "http://host/?q=1", "http://", ""],
)
def test_invalid_hosts_raise_configuration_error(raw):
    with pytest.raises(OllamaConfigurationError):
        resolve_ollama_host(raw, environ={})


def test_host_credentials_are_rejected_without_echo():
    with pytest.raises(OllamaConfigurationError) as info:
        resolve_ollama_host("https://user:hunter2pass@host.test", environ={})  # pragma: allowlist secret
    assert "hunter2pass" not in str(info.value)


# -- construction ----------------------------------------------------------


def test_backend_satisfies_protocol_and_reports_defaults():
    backend, _ = _backend(model="qwen2.5-coder:7b", max_tokens=256, timeout_sec=30)
    assert isinstance(backend, LLMBackend)
    assert backend.name == "ollama/qwen2.5-coder:7b"
    assert backend.api_mode == "chat"
    assert backend.backend_defaults == {
        "policy": "effective_backend_generation_defaults_v1",
        "max_tokens": 256,
        "provider_max_retries": 2,
        "timeout_sec": 30.0,
        "api_mode": "chat",
    }


@pytest.mark.parametrize(
    "kwargs",
    [
        {"temperature": -0.1},
        {"temperature": float("nan")},
        {"top_p": 0},
        {"top_p": 1.5},
        {"stop": []},
        {"stop": [""]},
        {"seed": True},
        {"num_ctx": 0},
        {"keep_alive": "forever"},
        {"timeout_sec": 0},
        {"retry_backoff_sec": -1},
        {"provider_max_retries": 11},
        {"headers": {"Bad Header": "x"}},
        {"headers": {"Authorization": "line\nbreak"}},
    ],
)
def test_invalid_arguments_are_rejected(kwargs):
    with pytest.raises(ValueError):
        _backend(**kwargs)


def test_request_options_carry_parameters_and_limits():
    backend, client = _backend(
        _response(),
        max_tokens=128,
        temperature=0.2,
        top_p=0.9,
        stop="```",
        seed=7,
        num_ctx=8192,
        keep_alive="5m",
    )
    backend.generate("prompt")
    call = client.calls[0]
    assert call["model"] == "llama3.1"
    assert call["stream"] is False
    assert call["keep_alive"] == "5m"
    assert call["options"] == {
        "num_predict": 128,
        "temperature": 0.2,
        "top_p": 0.9,
        "stop": ["```"],
        "seed": 7,
        "num_ctx": 8192,
    }
    assert backend.request_parameters == {
        "temperature": 0.2,
        "top_p": 0.9,
        "stop": ["```"],
        "seed": 7,
    }


def test_prompt_roles_become_system_messages():
    roles = {"mutation": {"system": "You edit code.", "developer": "Return a diff."}}
    backend, client = _backend(_response(), _response(), prompt_roles=roles)
    backend.generate("prompt", role="mutation")
    assert client.calls[0]["messages"] == [
        {"role": "system", "content": "You edit code."},
        {"role": "system", "content": "Return a diff."},
        {"role": "user", "content": "prompt"},
    ]
    backend.generate("other", role="analysis")
    assert client.calls[1]["messages"] == [{"role": "user", "content": "other"}]
    assert backend.prompt_role_policy_for_role("mutation")["message_roles"] == [
        "system",
        "developer",
        "user",
    ]


def test_empty_prompt_is_rejected_before_any_request():
    backend, client = _backend()
    with pytest.raises(ValueError):
        backend.generate("   ")
    assert client.calls == []


# -- successful responses and telemetry ------------------------------------


def test_success_returns_text_and_records_usage():
    backend, _ = _backend(_response("print('hi')"))
    assert backend.generate("prompt") == "print('hi')"
    metadata = backend.provider_response_metadata
    assert metadata["usage"] == {"input_tokens": 12, "output_tokens": 7, "total_tokens": 19}
    assert metadata["finish_reason"] == "stop"
    assert metadata["adapter_retry"]["attempts"] == 1
    assert metadata["adapter_retry"]["failed_attempts"] == 0
    items = {item["key"]: item["value"] for item in metadata["provider_diagnostics"]["items"]}
    assert items["completion_state"] == "final"
    assert items["total_duration_ns"] == 5_000
    assert items["thinking_chars"] == 0
    assert metadata["provider_diagnostics"]["omitted_items"] == 0
    validate_provider_response_metadata(metadata)


def test_partial_usage_omits_total():
    response = _response()
    del response["prompt_eval_count"]
    backend, _ = _backend(response)
    backend.generate("prompt")
    assert backend.provider_response_metadata["usage"] == {"output_tokens": 7}


def test_missing_done_reason_from_older_servers_is_accepted():
    response = _response()
    del response["done_reason"]
    backend, _ = _backend(response)
    assert backend.generate("prompt")
    items = {
        item["key"]: item["value"]
        for item in backend.provider_response_metadata["provider_diagnostics"]["items"]
    }
    assert items["done_reason"] == "missing"


def test_thinking_is_excluded_from_text_but_counted():
    response = _response("answer")
    response["message"]["thinking"] = "let me think"
    backend, _ = _backend(response)
    assert backend.generate("prompt") == "answer"
    items = {
        item["key"]: item["value"]
        for item in backend.provider_response_metadata["provider_diagnostics"]["items"]
    }
    assert items["thinking_chars"] == len("let me think")


def test_unknown_response_fields_are_tolerated_and_counted():
    backend, _ = _backend(_response(remote_host="x", remote_model="y"))
    assert backend.generate("prompt")
    items = {
        item["key"]: item["value"]
        for item in backend.provider_response_metadata["provider_diagnostics"]["items"]
    }
    assert items["unknown_response_fields"] == 2


def test_attribute_object_responses_are_supported():
    raw = SimpleNamespace(**_response("ok"))
    raw.message = SimpleNamespace(role="assistant", content="ok")
    backend, _ = _backend(raw)
    assert backend.generate("prompt") == "ok"


def test_typed_sdk_chat_response_is_supported():
    ollama = pytest.importorskip("ollama")
    raw = ollama.ChatResponse(**_response("typed"))
    backend, _ = _backend(raw)
    assert backend.generate("prompt") == "typed"
    assert backend.provider_response_metadata["usage"]["total_tokens"] == 19


# -- response contract violations ------------------------------------------


@pytest.mark.parametrize(
    ("overrides", "category"),
    [
        ({"done": False, "done_reason": None}, "incomplete"),
        ({"done_reason": "length"}, "incomplete"),
        ({"done": None}, "unsupported_completion_state"),
        ({"done_reason": "load"}, "unsupported_completion_state"),
        ({"message": None}, "unsupported_completion_state"),
        ({"message": {"role": "user", "content": "x"}}, "unsupported_completion_state"),
        ({"message": {"role": "assistant", "content": ""}}, "empty_text"),
        ({"message": {"role": "assistant", "content": 5}}, "non_text"),
        (
            {"message": {"role": "assistant", "content": "", "tool_calls": [{"function": {}}]}},
            "tool_call_only",
        ),
        (
            {"message": {"role": "assistant", "content": "x", "tool_calls": [{"function": {}}]}},
            "mixed_content",
        ),
        ({"message": {"role": "assistant", "content": "x", "images": ["b64"]}}, "mixed_content"),
    ],
)
def test_contract_violations_raise_provider_response_error(overrides, category):
    backend, client = _backend(_response(**overrides))
    with pytest.raises(ProviderResponseError) as info:
        backend.generate("prompt")
    assert info.value.category == category
    assert len(client.calls) == 1  # response errors are not retried
    metadata = backend.provider_response_metadata
    assert metadata["adapter_retry"]["failed_attempts"] == 1
    validate_provider_response_metadata(metadata)


def test_truncated_response_still_reports_usage():
    backend, _ = _backend(_response(done_reason="length"))
    with pytest.raises(ProviderResponseError):
        backend.generate("prompt")
    assert backend.provider_response_metadata["usage"]["total_tokens"] == 19
    assert backend.provider_response_metadata["finish_reason"] == "length"


def test_non_mapping_response_is_rejected():
    backend, _ = _backend("raw string")
    with pytest.raises(ProviderResponseError) as info:
        backend.generate("prompt")
    assert info.value.category == "unsupported_completion_state"


# -- errors, retries, cancellation -----------------------------------------


def test_connection_error_retries_then_raises_unreachable():
    backend, client = _backend(
        ConnectionError("refused"),
        ConnectionError("refused"),
        ConnectionError("refused"),
        provider_max_retries=2,
    )
    with pytest.raises(OllamaServerUnreachableError) as info:
        backend.generate("prompt")
    assert len(client.calls) == 3
    message = str(info.value)
    assert "not reachable at http://localhost:11434" in message
    assert "ollama serve" in message
    assert isinstance(info.value, ConnectionError)
    retry = backend.provider_response_metadata["adapter_retry"]
    assert retry["attempts"] == 3
    assert [f["error_type"] for f in retry["failures"]] == ["OllamaServerUnreachableError"] * 3


def test_transient_failure_then_success_records_retry():
    backend, client = _backend(TimeoutError("slow"), _response("ok"), provider_max_retries=1)
    assert backend.generate("prompt") == "ok"
    retry = backend.provider_response_metadata["adapter_retry"]
    assert retry["attempts"] == 2
    assert retry["failures"] == [{"attempt": 0, "error_type": "OllamaTimeoutError"}]


def test_zero_retries_makes_a_single_attempt():
    backend, client = _backend(TimeoutError("slow"), provider_max_retries=0)
    with pytest.raises(OllamaTimeoutError):
        backend.generate("prompt")
    assert len(client.calls) == 1


def test_unknown_exceptions_propagate_unchanged_without_retry():
    error = KeyError("bug")
    backend, client = _backend(error, _response())
    with pytest.raises(KeyError) as info:
        backend.generate("prompt")
    assert info.value is error
    assert len(client.calls) == 1


def test_httpx_transport_errors_are_classified():
    httpx = pytest.importorskip("httpx")
    request = httpx.Request("POST", "http://localhost:11434/api/chat")
    backend, _ = _backend(
        httpx.ReadTimeout("t", request=request),
        httpx.RemoteProtocolError("p", request=request),
        provider_max_retries=0,
    )
    with pytest.raises(OllamaTimeoutError):
        backend.generate("prompt")
    with pytest.raises(OllamaServerUnreachableError):
        backend.generate("prompt")


@pytest.mark.parametrize(
    ("status", "retryable", "calls"),
    [(429, True, 2), (503, True, 2), (400, False, 1), (500, True, 2)],
)
def test_sdk_response_errors_map_to_typed_errors(status, retryable, calls):
    ollama = pytest.importorskip("ollama")
    errors = [ollama.ResponseError('{"error": "boom"}', status) for _ in range(2)]
    backend, client = _backend(*errors, provider_max_retries=1)
    with pytest.raises(OllamaRequestError) as info:
        backend.generate("prompt")
    assert info.value.status_code == status
    assert info.value.retryable is retryable
    assert "boom" in str(info.value)
    assert len(client.calls) == calls


def test_model_not_found_has_pull_hint_and_is_not_retried():
    ollama = pytest.importorskip("ollama")
    backend, client = _backend(
        ollama.ResponseError('{"error": "model \\"llama3.1\\" not found"}', 404),
        _response(),
    )
    with pytest.raises(OllamaModelNotFoundError) as info:
        backend.generate("prompt")
    assert "ollama pull llama3.1" in str(info.value)
    assert info.value.status_code == 404
    assert len(client.calls) == 1


def test_sdk_request_error_is_not_retried():
    ollama = pytest.importorskip("ollama")
    backend, client = _backend(ollama.RequestError("must provide a model"), _response())
    with pytest.raises(OllamaRequestError):
        backend.generate("prompt")
    assert len(client.calls) == 1


def test_header_values_are_redacted_from_errors_and_repr():
    ollama = pytest.importorskip("ollama")
    backend, _ = _backend(
        ollama.ResponseError(f"proxy rejected token {FAKE_TOKEN}", 401),
        headers={"X-Proxy-Token": FAKE_TOKEN},
    )
    with pytest.raises(OllamaRequestError) as info:
        backend.generate("prompt")
    assert FAKE_TOKEN not in str(info.value)
    assert "[REDACTED]" in str(info.value)
    assert info.value.__cause__ is None
    assert FAKE_TOKEN not in repr(backend)
    assert "X-Proxy-Token" in repr(backend)
    assert FAKE_TOKEN not in str(backend.client_context)
    assert FAKE_TOKEN not in str(backend.backend_defaults)


def test_headers_are_forwarded_to_sdk_client():
    pytest.importorskip("ollama")
    backend = OllamaBackend(
        environ={},
        host="https://ollama.example.test",
        headers={"Authorization": f"Bearer {FAKE_TOKEN}"},
    )
    assert backend._client._client.headers["authorization"] == f"Bearer {FAKE_TOKEN}"
    assert str(backend._client._client.base_url).startswith("https://ollama.example.test")


def test_cancel_before_first_attempt():
    backend, client = _backend(_response())
    event = threading.Event()
    event.set()
    with pytest.raises(OllamaCallCancelledError):
        backend.generate_cancellable("prompt", cancel_event=event)
    assert client.calls == []


def test_cancel_interrupts_retry_backoff():
    event = threading.Event()

    class CancellingClient(FakeClient):
        def chat(self, **kwargs):
            event.set()
            return super().chat(**kwargs)

    client = CancellingClient(ConnectionError("down"), _response())
    backend = OllamaBackend(
        client=client, environ={}, retry_backoff_sec=30.0, provider_max_retries=2
    )
    with pytest.raises(OllamaCallCancelledError):
        backend.generate_cancellable("prompt", cancel_event=event)
    assert len(client.calls) == 1


# -- real SDK client, blocked sockets --------------------------------------


def test_real_sdk_client_against_blocked_socket_reports_unreachable():
    pytest.importorskip("ollama")
    backend = OllamaBackend(
        environ={},
        host="http://127.0.0.1:9",
        provider_max_retries=0,
        timeout_sec=2,
    )
    with pytest.raises(OllamaServerUnreachableError) as info:
        backend.generate("prompt")
    assert "http://127.0.0.1:9" in str(info.value)


# -- ensemble integration --------------------------------------------------


def test_ensemble_records_ollama_usage_and_host():
    backend, _ = _backend(_response("ok"))
    ensemble = LLMEnsemble([backend])
    text, idx = ensemble.generate("prompt")
    assert (text, idx) == ("ok", 0)
    record = ensemble.last_call
    assert record["status"] == "ok"
    assert record["usage"] == {"input_tokens": 12, "output_tokens": 7, "total_tokens": 19}
    assert record["finish_reason"] == "stop"


def test_ensemble_classifies_unreachable_as_transport():
    backend, _ = _backend(ConnectionError("down"), provider_max_retries=0)
    ensemble = LLMEnsemble([backend])
    with pytest.raises(OllamaServerUnreachableError):
        ensemble.generate("prompt")
    assert ensemble.last_call["provider_failure_category"] == "transport"


# -- optional SDK ----------------------------------------------------------


def test_missing_sdk_raises_typed_error_with_install_hint(monkeypatch):
    monkeypatch.setitem(sys.modules, "ollama", None)
    with pytest.raises(OllamaSDKUnavailableError) as info:
        OllamaBackend(environ={})
    assert OLLAMA_INSTALL_HINT in str(info.value)
    assert isinstance(info.value, ImportError)


def test_injected_client_does_not_need_sdk(monkeypatch):
    monkeypatch.setitem(sys.modules, "ollama", None)
    backend, _ = _backend(_response("ok"))
    assert backend.generate("prompt") == "ok"


def test_importing_backend_module_does_not_load_sdk():
    code = (
        "import sys, libreevolve.llm.ollama\n"
        "assert 'ollama' not in sys.modules, 'ollama SDK loaded at import'\n"
    )
    subprocess.run([sys.executable, "-c", code], check=True, cwd=ROOT)
