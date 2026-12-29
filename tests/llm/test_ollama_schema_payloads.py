"""Offline structured response tests for the Ollama chat adapter."""

from __future__ import annotations

import threading

import pytest

from libreevolve.llm.ensemble import ProviderResponseError
from libreevolve.llm.ollama import OllamaBackend
from libreevolve.llm.response_schema import validate_schema


SCHEMA = {
    "type": "object",
    "properties": {"score": {"type": "integer"}, "note": {"type": "string"}},
    "required": ["score", "note"],
}


def _response(content: str) -> dict:
    return {
        "model": "llama3.1",
        "message": {"role": "assistant", "content": content},
        "done": True,
        "done_reason": "stop",
        "prompt_eval_count": 8,
        "eval_count": 3,
    }


class ChatClient:
    def __init__(self, *responses: dict) -> None:
        self.responses = list(responses)
        self.calls: list[dict] = []

    def chat(self, **kwargs: object) -> dict:
        self.calls.append(kwargs)
        return self.responses.pop(0)


def test_schema_is_sent_as_format_separate_from_sampling_options_and_parsed():
    client = ChatClient(_response('{"score": 4, "note": "ok"}'))
    backend = OllamaBackend(
        client=client,
        environ={},
        temperature=0.25,
        num_ctx=4096,
        max_tokens=128,
        retry_backoff_sec=0,
    )

    validated_schema = validate_schema(SCHEMA)
    assert backend.generate(
        "grade this", response_json_schema=validated_schema
    ) == '{"score": 4, "note": "ok"}'

    request = client.calls[0]
    assert request["format"] == {
        "type": "object",
        "properties": {"score": {"type": "integer"}, "note": {"type": "string"}},
        "required": ["note", "score"],
        "additionalProperties": False,
    }
    assert request["options"] == {"num_predict": 128, "temperature": 0.25, "num_ctx": 4096}
    assert "response_json_schema" not in request
    assert backend.provider_response_metadata["usage"] == {
        "input_tokens": 8,
        "output_tokens": 3,
        "total_tokens": 11,
    }
    assert backend.provider_response_metadata["adapter_retry"]["attempts"] == 1


@pytest.mark.parametrize(
    ("content", "category"),
    [
        ('{"score": ', "invalid_json"),
        ('{"score": true, "note": "private response text"}', "schema_mismatch"),
        ('{"score": 2}', "schema_mismatch"),
    ],
)
def test_invalid_json_or_schema_violation_uses_provider_failure_path(content, category):
    client = ChatClient(_response(content))
    backend = OllamaBackend(
        client=client,
        environ={},
        provider_max_retries=2,
        retry_backoff_sec=0,
    )

    with pytest.raises(ProviderResponseError) as error:
        backend.generate("grade this", response_json_schema=SCHEMA)

    assert error.value.category == "unsupported_completion_state"
    assert category in str(error.value)
    assert "private response text" not in str(error.value)
    assert len(client.calls) == 1
    metadata = backend.provider_response_metadata
    assert metadata["usage"] == {"input_tokens": 8, "output_tokens": 3, "total_tokens": 11}
    assert metadata["adapter_retry"]["attempts"] == 1
    assert metadata["adapter_retry"]["failed_attempts"] == 1
    assert "private response text" not in repr(metadata)
    assert "response_json_schema" not in repr(metadata)


def test_cancellable_generation_sends_schema_and_checks_reply():
    client = ChatClient(_response('{"score": 2}'))
    backend = OllamaBackend(client=client, environ={}, retry_backoff_sec=0)

    with pytest.raises(ProviderResponseError, match="schema_mismatch"):
        backend.generate_cancellable(
            "grade this", cancel_event=threading.Event(), response_json_schema=SCHEMA
        )

    assert client.calls[0]["format"]["required"] == ["note", "score"]


def test_default_request_does_not_add_format():
    client = ChatClient(_response("plain text"))
    backend = OllamaBackend(client=client, environ={}, retry_backoff_sec=0)

    assert backend.generate("prompt") == "plain text"
    assert "format" not in client.calls[0]

