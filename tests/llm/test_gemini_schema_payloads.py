"""Gemini structured output contract tests using the offline fake SDK."""

from __future__ import annotations

from copy import deepcopy
from types import SimpleNamespace

import pytest

from libreevolve.llm.ensemble import ProviderResponseError
from libreevolve.llm.gemini import GeminiBackend


class FakeModels:
    def __init__(self, *responses):
        self.responses = list(responses)
        self.calls = []

    def generate_content(self, *, model, contents, config):
        self.calls.append({"model": model, "contents": contents, "config": config})
        outcome = self.responses.pop(0)
        if isinstance(outcome, BaseException):
            raise outcome
        return outcome


def _response(text, *, finish="STOP", usage=(3, 4, 7)):
    return SimpleNamespace(
        candidates=[
            SimpleNamespace(
                finish_reason=finish,
                content=SimpleNamespace(
                    parts=[SimpleNamespace(text=text, thought=None, function_call=None, tool_call=None)]
                ),
            )
        ],
        usage_metadata=SimpleNamespace(
            prompt_token_count=usage[0],
            candidates_token_count=usage[1],
            total_token_count=usage[2],
        ),
        response_id="fake-response",
        model_version="fake-model",
        prompt_feedback=None,
    )


def _backend(*responses, **kwargs):
    models = FakeModels(*responses)
    backend = GeminiBackend(
        model="gemini-test-flash",
        client=SimpleNamespace(models=models),
        sleep=lambda _: None,
        **kwargs,
    )
    return backend, models


SCHEMA = {
    "type": "object",
    "properties": {
        "label": {"type": "string"},
        "score": {"type": "integer"},
        "details": {
            "type": "object",
            "properties": {"source": {"type": "string"}},
            "required": ["source"],
        },
    },
    "required": ["label", "score"],
}


class _TemporaryProviderError(Exception):
    code = 503
    message = "temporary"


def test_schema_is_forwarded_and_valid_json_is_accepted_without_mutating_input():
    schema = deepcopy(SCHEMA)
    before = deepcopy(schema)
    backend, models = _backend(
        _response('{"label":"ok","score":2}'),
        temperature=0.25,
        top_p=0.8,
        prompt_roles={"feedback": {"system": "Return typed feedback."}},
    )

    result = backend.generate("extract", role="feedback", response_json_schema=schema)

    assert result == '{"label":"ok","score":2}'
    config = models.calls[0]["config"]
    assert config["response_mime_type"] == "application/json"
    native_schema = config["response_json_schema"]
    assert native_schema["additionalProperties"] is False
    assert native_schema["properties"]["details"]["additionalProperties"] is False
    assert native_schema["properties"]["details"]["properties"] == {
        "source": {"type": "string"}
    }
    assert schema == before
    assert config["temperature"] == 0.25
    assert config["top_p"] == 0.8
    assert config["max_output_tokens"] == 4096
    assert config["system_instruction"] == "Return typed feedback."
    assert schema == before
    assert backend.provider_response_metadata["usage"]["total_tokens"] == 7


@pytest.mark.parametrize(
    ("text", "category"),
    [("{broken", "invalid_json"), ('{"label":"ok","score":"two"}', "schema_mismatch")],
)
def test_invalid_structured_response_is_rejected_without_retry(text, category):
    backend, models = _backend(_response(text), provider_max_retries=3)

    with pytest.raises(ProviderResponseError) as error:
        backend.generate("extract", response_json_schema=SCHEMA)

    assert error.value.category == "incomplete"
    assert category in str(error.value)
    assert len(models.calls) == 1
    assert backend.provider_response_metadata["usage"]["total_tokens"] == 7


def test_blocked_structured_output_keeps_provider_safety_error():
    backend, models = _backend(_response(None, finish="SAFETY"), provider_max_retries=2)

    with pytest.raises(ProviderResponseError) as error:
        backend.generate("extract", response_json_schema=SCHEMA)

    assert error.value.category == "refusal"
    assert len(models.calls) == 1


def test_truncated_structured_output_keeps_incomplete_error_without_retry():
    backend, models = _backend(_response('{"label":"partial"', finish="MAX_TOKENS"), provider_max_retries=2)

    with pytest.raises(ProviderResponseError) as error:
        backend.generate("extract", response_json_schema=SCHEMA)

    assert error.value.category == "incomplete"
    assert len(models.calls) == 1


def test_ordinary_request_keeps_text_configuration_path():
    backend, models = _backend(_response("plain text"))

    assert backend.generate("hello") == "plain text"
    config = models.calls[0]["config"]
    assert "response_mime_type" not in config
    assert "response_json_schema" not in config


def test_schema_snapshot_is_independent_between_calls():
    schema = deepcopy(SCHEMA)
    backend, models = _backend(
        _response('{"label":"first","score":1}'),
        _response('{"label":"second","score":2}'),
    )

    backend.generate("first", response_json_schema=schema)
    schema["properties"]["score"]["type"] = "string"
    backend.generate("second", response_json_schema=SCHEMA)

    assert models.calls[0]["config"]["response_json_schema"]["properties"]["score"]["type"] == "integer"
    assert models.calls[1]["config"]["response_json_schema"]["additionalProperties"] is False
    assert models.calls[1]["config"]["response_json_schema"]["properties"]["details"]["additionalProperties"] is False
    assert models.calls[0]["config"]["response_json_schema"] is not models.calls[1]["config"]["response_json_schema"]


def test_unsupported_schema_is_rejected_before_provider_call():
    backend, models = _backend(_response('{"ok":true}'))
    unsupported = {"type": "object", "properties": {}, "additionalProperties": True}

    with pytest.raises(ValueError):
        backend.generate("extract", response_json_schema=unsupported)

    assert models.calls == []


@pytest.mark.parametrize("invalid_input", ["schema", "prompt"])
def test_invalid_request_clears_previous_call_metadata(invalid_input):
    backend, models = _backend(
        _TemporaryProviderError("temporary"),
        _response("success"),
        provider_max_retries=1,
        retry_backoff_sec=0,
    )
    assert backend.generate("first") == "success"
    assert backend.provider_response_metadata["usage"]["total_tokens"] == 7
    assert backend.provider_response_metadata["adapter_retry"]["attempts"] == 2

    with pytest.raises(ValueError):
        if invalid_input == "schema":
            backend.generate(
                "next",
                response_json_schema={"type": "object", "properties": {}, "additionalProperties": True},
            )
        else:
            backend.generate("")

    assert len(models.calls) == 2
    assert backend.provider_response_metadata == {}


def test_retry_reuses_an_unchanged_schema_configuration():
    backend, models = _backend(
        _TemporaryProviderError("temporary"),
        _response('{"label":"ok","score":4}'),
        provider_max_retries=1,
        retry_backoff_sec=0,
    )

    assert backend.generate("extract", response_json_schema=SCHEMA) == '{"label":"ok","score":4}'

    assert len(models.calls) == 2
    assert models.calls[0]["config"] == models.calls[1]["config"]
    assert models.calls[0]["config"]["response_mime_type"] == "application/json"
    native_schema = models.calls[0]["config"]["response_json_schema"]
    assert native_schema["additionalProperties"] is False
    assert native_schema["properties"]["details"]["additionalProperties"] is False
