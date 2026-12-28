"""Offline checks for opt-in Anthropic request prefix caching."""

import threading
from types import SimpleNamespace

import pytest

from libreevolve.llm.anthropic import AnthropicBackend, AnthropicCancelledError, AnthropicUsage
from tests.llm.test_anthropic_response_contract import (
    FakeAPIConnectionError,
    FakeClient,
    _fake_sdk,
    _message,
)


@pytest.fixture
def make_backend(monkeypatch):
    monkeypatch.setattr("libreevolve.llm.anthropic._load_anthropic_sdk", _fake_sdk)
    monkeypatch.setenv("ANTHROPIC_API_KEY", "fixture")

    def make(client, **kwargs):
        return AnthropicBackend("fake-model", client=client, sleep=lambda _: None, **kwargs)

    return make


def test_enabled_exact_payload_and_role(make_backend):
    client = FakeClient()
    backend = make_backend(client, prompt_prefix_caching=True,
                           prompt_roles={"mutation": {"system": "System", "developer": "Dev"}})
    assert backend.generate("  static\n dynamic ", prefix_text="  static\n", role="mutation")
    assert client.requests == [{
        "model": "fake-model", "max_tokens": 4096,
        "system": "System\n\nDev",
        "messages": [{"role": "user", "content": [
            {"type": "text", "text": "  static\n", "cache_control": {"type": "ephemeral"}},
            {"type": "text", "text": " dynamic "},
        ]}],
    }]


def test_full_prefix_and_absent_prefix(make_backend):
    backend = make_backend(FakeClient(), prompt_prefix_caching=True)
    assert backend.build_request("full", prefix_text="full")["messages"][0]["content"] == [
        {"type": "text", "text": "full", "cache_control": {"type": "ephemeral"}}
    ]
    assert backend.build_request("full")["messages"][0]["content"] == "full"


def test_disabled_keeps_string_payload(make_backend):
    client = FakeClient()
    backend = make_backend(client)
    backend.generate("original", prefix_text="unrelated")
    assert client.requests[0]["messages"] == [{"role": "user", "content": "original"}]


@pytest.mark.parametrize("prefix", ["", "other", "prompt extra", 42, False])
def test_invalid_prefix_has_no_sdk_side_effect(make_backend, prefix):
    client = FakeClient()
    backend = make_backend(client, prompt_prefix_caching=True)
    with pytest.raises(ValueError, match="prefix_text"):
        backend.generate("prompt", prefix_text=prefix)
    assert client.requests == []


@pytest.mark.parametrize("flag", [None, 0, 1, "true"])
def test_option_requires_bool(make_backend, flag):
    with pytest.raises(ValueError, match="prompt_prefix_caching"):
        make_backend(FakeClient(), prompt_prefix_caching=flag)


def test_retry_uses_same_payload_and_records_usage(make_backend):
    client = FakeClient(FakeAPIConnectionError("disconnected"), _message(usage=SimpleNamespace(
        input_tokens=5, output_tokens=2, cache_creation_input_tokens=12, cache_read_input_tokens=8)))
    backend = make_backend(client, prompt_prefix_caching=True)
    backend.generate("prefix suffix", prefix_text="prefix")
    assert len(client.requests) == 2 and client.requests[0] == client.requests[1]
    assert backend.last_usage == AnthropicUsage(5, 2, 12, 8)
    diagnostics = {item["key"]: item["value"] for item in
                   backend.provider_response_metadata["provider_diagnostics"]["items"]}
    assert diagnostics["cache_creation_input_tokens"] == 12
    assert diagnostics["cache_read_input_tokens"] == 8


def test_missing_usage_and_cancellable_prefix(make_backend):
    message = _message()
    message.usage = None
    client = FakeClient(message)
    backend = make_backend(client, prompt_prefix_caching=True)
    backend.generate_cancellable("prefix suffix", prefix_text="prefix", cancel_event=threading.Event())
    assert client.requests[0]["messages"][0]["content"][0]["cache_control"] == {"type": "ephemeral"}
    assert backend.last_usage == AnthropicUsage()
    diagnostics = backend.provider_response_metadata["provider_diagnostics"]["items"]
    assert all(item["key"] != "cache_read_input_tokens" for item in diagnostics)


def test_cancelled_before_attempt_and_during_retry(make_backend):
    event = threading.Event()
    event.set()
    client = FakeClient()
    backend = make_backend(client, prompt_prefix_caching=True)
    with pytest.raises(AnthropicCancelledError):
        backend.generate_cancellable("prefix suffix", prefix_text="prefix", cancel_event=event)
    assert not client.requests

    event.clear()
    client = FakeClient(FakeAPIConnectionError("disconnected"))
    backend = AnthropicBackend("fake-model", client=client, prompt_prefix_caching=True,
                               sleep=lambda _: event.set())
    with pytest.raises(AnthropicCancelledError):
        backend.generate_cancellable("prefix suffix", prefix_text="prefix", cancel_event=event)
    assert len(client.requests) == 1
    assert client.requests[0]["messages"][0]["content"][0]["text"] == "prefix"
