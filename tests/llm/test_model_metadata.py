"""Metadata probes use only fake clients and never open sockets."""

import socket
import time
from types import SimpleNamespace

import pytest

from libreevolve.llm.model_metadata import lookup_model


@pytest.fixture(autouse=True)
def no_sockets(monkeypatch):
    def forbidden(*args, **kwargs):
        raise AssertionError("socket used")

    monkeypatch.setattr(socket, "socket", forbidden)


class Models:
    def __init__(self, reply):
        self.reply = reply
        self.calls = []

    def retrieve(self, model):
        self.calls.append(model)
        return self.reply

    def get(self, *, model):
        self.calls.append(model)
        return self.reply

    def create(self, *args, **kwargs):
        raise AssertionError("generation forbidden")

    generate_content = create


class Client:
    def __init__(self, reply):
        self.models = Models(reply)
        self.reply = reply
        self.calls = 0

    def list(self):
        self.calls += 1
        return self.reply

    def generate(self, *args, **kwargs):
        raise AssertionError("generation forbidden")

    chat = generate


@pytest.mark.parametrize(
    ("provider", "reply", "family", "size"),
    [
        ("openai", {"id": "example", "context_window": 4096, "family": "test"}, "test", 4096),
        ("anthropic", SimpleNamespace(id="example"), None, None),
        ("gemini", {"name": "models/example", "input_token_limit": 8192}, None, 8192),
        ("ollama", {"models": [{"name": "other"}, {"name": "example", "details": {"family": "llama"}}]}, "llama", None),
    ],
)
def test_metadata_only(provider, reply, family, size):
    client = Client(reply)
    result = lookup_model(provider, "example", client=client, host="http://localhost:11434" if provider == "ollama" else None)
    assert (result.status, result.family, result.context_size) == ("ok", family, size)
    assert client.calls == (1 if provider == "ollama" else 0)
    assert client.models.calls == ([] if provider == "ollama" else ["example"])


@pytest.mark.parametrize("provider", ["openai", "anthropic", "gemini", "ollama"])
def test_missing_and_malformed(provider):
    host = "http://localhost:11434" if provider == "ollama" else None
    reply = {"models": [{"name": "other"}]} if provider == "ollama" else {"id" if provider != "gemini" else "name": "other"}
    assert lookup_model(provider, "example", client=Client(reply), host=host).status == "not_found"
    assert lookup_model(provider, "example", client=Client({}), host=host).status == "malformed_response"


@pytest.mark.parametrize("status,expected", [(401, "unauthorized"), (403, "unauthorized"), (404, "not_found"), (500, "unavailable")])
def test_failure_is_safe(status, expected):
    class Failure(Exception):
        status_code = status

    class BadModels:
        def retrieve(self, model):
            raise Failure("secret-value http://private.invalid")

    result = lookup_model("openai", "example", client=SimpleNamespace(models=BadModels()))
    assert result.status == expected
    assert "secret-value" not in repr(result)
    assert "private.invalid" not in repr(result)


def test_ollama_host_rejected_before_client_call():
    client = Client({"models": []})
    assert lookup_model("ollama", "example", client=client, host="http://remote.example").status == "invalid_configuration"
    assert client.calls == 0
    assert lookup_model("ollama", "example", client=client).status == "invalid_configuration"


def test_timeout_is_bounded():
    class Slow:
        def retrieve(self, model):
            time.sleep(0.2)
            return {"id": model}

    start = time.monotonic()
    result = lookup_model("openai", "example", client=SimpleNamespace(models=Slow()), timeout_sec=0.02)
    assert result.status == "timeout"
    assert time.monotonic() - start < 0.15


def test_bad_optional_fields_not_exposed():
    result = lookup_model("openai", "example", client=Client({"id": "example", "family": "secret value with spaces", "context_window": -1}))
    assert result.status == "malformed_response"
    assert "secret" not in repr(result)


def test_missing_dependency_is_safe(monkeypatch):
    from libreevolve.llm import openai

    def missing():
        raise ImportError("secret-value")

    monkeypatch.setattr(openai, "_load_openai_sdk", missing)
    result = lookup_model("openai", "example", environ={"OPENAI_API_KEY": "secret-value"})
    assert result.status == "unavailable"
    assert "secret-value" not in repr(result)


def test_client_construction_uses_timeout_and_environment(monkeypatch):
    from libreevolve.llm import openai

    seen = {}

    def factory(**kwargs):
        seen.update(kwargs)
        return Client({"id": "example"})

    monkeypatch.setattr(openai, "_load_openai_sdk", lambda: SimpleNamespace(OpenAI=factory))
    result = lookup_model("openai", "example", timeout_sec=2, environ={"OPENAI_API_KEY": "key", "OPENAI_BASE_URL": "https://example.com/v1"})
    assert result.status == "ok"
    assert seen["timeout"] == 2
    assert seen["max_retries"] == 0
    assert seen["base_url"] == "https://example.com/v1"


def test_invalid_configuration_has_no_side_effects():
    client = Client({"id": "example"})
    assert lookup_model("openai", "example", client=client, base_url="https://" + "user" + ":" + "password@example.com").status == "invalid_configuration"
    assert lookup_model("openai", "example", client=client, timeout_sec=float("inf")).status == "invalid_configuration"
    assert client.models.calls == []


def test_broken_response_access_is_malformed_and_safe():
    class BrokenReply:
        @property
        def id(self):
            raise ValueError("secret-value")

    result = lookup_model("openai", "example", client=Client(BrokenReply()))
    assert result.status == "malformed_response"
    assert "secret-value" not in repr(result)
