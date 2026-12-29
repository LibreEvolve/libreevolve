"""Offline tests for the provider-neutral generation adapter contract.

Every model here is a fake: no provider SDK is imported and no request
leaves the process.
"""
from __future__ import annotations

import json
import threading
from types import SimpleNamespace

import pytest

from libreevolve.llm.adapter_contract import (
    FinishReason,
    GenerationAdapter,
    GenerationRequest,
    GenerationResponse,
    ProviderAdapterError,
    ProviderErrorKind,
    TextBackendAdapter,
    TokenUsage,
    map_provider_error,
    normalize_finish_reason,
    normalize_token_usage,
    run_generation,
)
from libreevolve.llm.codex_cli import CodexCLIBackend, _codex_json_metadata
from libreevolve.llm.provider_metadata import validate_provider_response_metadata


# ---------------------------------------------------------------------------
# Fake provider models
# ---------------------------------------------------------------------------


class _FakeAdapter:
    """Base fake that turns a canned provider payload into a response."""

    name = "fake"
    supported_parameters = frozenset({"temperature", "top_p", "stop", "seed"})

    def __init__(self, payload: object = None, error: BaseException | None = None):
        self.payload = payload
        self.error = error
        self.calls: list[GenerationRequest] = []
        self.seen_parameters: list[dict] = []

    def generate_response(self, request, *, cancel_event=None):
        self.calls.append(request)
        sdk_kwargs = request.parameters_dict()
        self.seen_parameters.append(json.loads(json.dumps(sdk_kwargs)))
        # A careless adapter mutates what it was handed; the request must not
        # change as a result.
        sdk_kwargs["temperature"] = 99.0
        sdk_kwargs.setdefault("injected", True)
        if self.error is not None:
            raise self.error
        return self.to_response(self.payload)

    def to_response(self, payload):  # pragma: no cover - overridden
        raise NotImplementedError


class FakeChatCompletions(_FakeAdapter):
    name = "fake-chat-completions"

    def to_response(self, payload):
        choice = payload["choices"][0]
        return GenerationResponse(
            text=choice["message"]["content"],
            finish_reason=normalize_finish_reason(choice.get("finish_reason")),
            raw_finish_reason=choice.get("finish_reason"),
            usage=normalize_token_usage(payload.get("usage")),
            provider=self.name,
            model=payload.get("model"),
            response_id=payload.get("id"),
        )


class FakeMessages(_FakeAdapter):
    name = "fake-messages"

    def to_response(self, payload):
        return GenerationResponse(
            text="".join(block.text for block in payload.content),
            finish_reason=normalize_finish_reason(payload.stop_reason),
            raw_finish_reason=payload.stop_reason,
            usage=normalize_token_usage(payload.usage),
            provider=self.name,
            response_id=payload.id,
        )


class FakeGenerateContent(_FakeAdapter):
    name = "fake-generate-content"

    def to_response(self, payload):
        candidate = payload["candidates"][0]
        return GenerationResponse(
            text=candidate["content"],
            finish_reason=normalize_finish_reason(candidate.get("finishReason")),
            raw_finish_reason=candidate.get("finishReason"),
            usage=normalize_token_usage(payload.get("usageMetadata")),
            provider=self.name,
        )


class FakeLocalChat(_FakeAdapter):
    name = "fake-local-chat"

    def to_response(self, payload):
        return GenerationResponse(
            text=payload["message"]["content"],
            finish_reason=normalize_finish_reason(payload.get("done_reason")),
            raw_finish_reason=payload.get("done_reason"),
            usage=normalize_token_usage(payload),
            provider=self.name,
        )


def _request(**parameters) -> GenerationRequest:
    return GenerationRequest(
        prompt="Improve the packing heuristic.",
        model="fake-model",
        parameters=parameters or {"temperature": 0.2, "stop": ["</code>"]},
    )


# ---------------------------------------------------------------------------
# Immutable request parameters
# ---------------------------------------------------------------------------


def test_request_is_frozen():
    request = _request()
    with pytest.raises(AttributeError):
        request.prompt = "other"  # type: ignore[misc]
    with pytest.raises(TypeError):
        request.parameters["temperature"] = 1.0  # type: ignore[index]
    with pytest.raises(AttributeError):
        request.parameters["stop"].append("x")  # type: ignore[attr-defined]


def test_request_copies_caller_parameters():
    nested = {"temperature": 0.5, "stop": ["a"], "extra": {"k": [1, 2]}}
    request = GenerationRequest(prompt="p", parameters=nested)
    nested["temperature"] = 2.0
    nested["stop"].append("b")
    nested["extra"]["k"].append(3)
    assert request.parameters_dict() == {
        "temperature": 0.5,
        "stop": ["a"],
        "extra": {"k": [1, 2]},
    }
    with pytest.raises(TypeError):
        request.parameters["extra"]["k"] = ()  # type: ignore[index]


@pytest.mark.parametrize(
    "adapter_cls, payload",
    [
        (
            FakeChatCompletions,
            {
                "id": "chatcmpl-1",
                "choices": [{"message": {"content": "x"}, "finish_reason": "stop"}],
                "usage": {"prompt_tokens": 1, "completion_tokens": 1},
            },
        ),
        (
            FakeLocalChat,
            {"message": {"content": "x"}, "done_reason": "stop"},
        ),
    ],
)
def test_adapter_cannot_mutate_request(adapter_cls, payload):
    request = _request()
    before = request.to_record()
    fingerprint = request.fingerprint()
    adapter = adapter_cls(payload)
    run_generation(adapter, request)
    run_generation(adapter, request)
    assert request.to_record() == before
    assert request.fingerprint() == fingerprint
    assert adapter.seen_parameters[1] == {"temperature": 0.2, "stop": ["</code>"]}


def test_with_parameters_returns_new_request():
    request = _request()
    updated = request.with_parameters(temperature=0.9, seed=7)
    assert request.parameters_dict() == {"temperature": 0.2, "stop": ["</code>"]}
    assert updated.parameters_dict() == {
        "temperature": 0.9,
        "stop": ["</code>"],
        "seed": 7,
    }
    assert updated.fingerprint() != request.fingerprint()
    assert updated.prompt == request.prompt and updated.model == request.model


def test_request_equality_and_record_omit_prompt_text():
    a = _request()
    b = _request()
    assert a == b
    record = a.to_record()
    assert "Improve the packing" not in json.dumps(record)
    assert record["prompt_chars"] == len(a.prompt)
    assert len(record["prompt_sha256"]) == 64
    with pytest.raises(TypeError):
        hash(a)


@pytest.mark.parametrize(
    "kwargs, error",
    [
        ({"prompt": "  "}, ValueError),
        ({"prompt": "p", "max_output_tokens": 0}, ValueError),
        ({"prompt": "p", "max_output_tokens": True}, ValueError),
        ({"prompt": "p", "model": ""}, ValueError),
        ({"prompt": "p", "parameters": {"Temperature": 1}}, ValueError),
        ({"prompt": "p", "parameters": {"prompt": "x"}}, ValueError),
        ({"prompt": "p", "parameters": {"temperature": float("nan")}}, ValueError),
        ({"prompt": "p", "parameters": {"stop": {1: "x"}}}, ValueError),
        ({"prompt": "p", "parameters": {"seed": object()}}, TypeError),
        ({"prompt": "p", "parameters": [("seed", 1)]}, TypeError),
    ],
)
def test_request_validation(kwargs, error):
    with pytest.raises(error):
        GenerationRequest(**kwargs)


def test_unsupported_parameters_are_refused_not_dropped():
    adapter = FakeLocalChat({"message": {"content": "x"}})
    adapter.supported_parameters = frozenset({"temperature"})
    with pytest.raises(ProviderAdapterError) as info:
        run_generation(adapter, _request(temperature=0.1, top_k=5))
    assert info.value.kind is ProviderErrorKind.INVALID_REQUEST
    assert "top_k" in str(info.value)
    assert adapter.calls == []


# ---------------------------------------------------------------------------
# Normalized token usage
# ---------------------------------------------------------------------------


def test_fake_models_normalize_usage_to_one_shape():
    chat = run_generation(
        FakeChatCompletions(
            {
                "id": "chatcmpl-1",
                "model": "fake-model",
                "choices": [{"message": {"content": "a"}, "finish_reason": "stop"}],
                "usage": {"prompt_tokens": 10, "completion_tokens": 4, "total_tokens": 14},
            }
        ),
        _request(),
    )
    messages = run_generation(
        FakeMessages(
            SimpleNamespace(
                id="msg_1",
                content=[SimpleNamespace(text="b")],
                stop_reason="end_turn",
                usage=SimpleNamespace(input_tokens=10, output_tokens=4),
            )
        ),
        _request(),
    )
    gemini = run_generation(
        FakeGenerateContent(
            {
                "candidates": [{"content": "c", "finishReason": "STOP"}],
                "usageMetadata": {
                    "promptTokenCount": 10,
                    "candidatesTokenCount": 4,
                    "totalTokenCount": 14,
                },
            }
        ),
        _request(),
    )
    local = run_generation(
        FakeLocalChat(
            {
                "message": {"content": "d"},
                "done_reason": "stop",
                "prompt_eval_count": 10,
                "eval_count": 4,
            }
        ),
        _request(),
    )
    expected = TokenUsage(input_tokens=10, output_tokens=4, total_tokens=14)
    for response in (chat, messages, gemini, local):
        assert response.usage == expected
        assert response.finish_reason is FinishReason.STOP
        metadata = response.to_provider_response_metadata()
        assert metadata["usage"] == {
            "input_tokens": 10,
            "output_tokens": 4,
            "total_tokens": 14,
        }
        assert validate_provider_response_metadata(metadata) == metadata


def test_missing_usage_stays_unknown_never_zero():
    response = run_generation(
        FakeChatCompletions(
            {"choices": [{"message": {"content": "a"}, "finish_reason": "stop"}]}
        ),
        _request(),
    )
    assert response.usage == TokenUsage(None, None, None)
    assert not response.usage.observed
    assert response.usage.to_provider_usage() is None
    assert response.to_provider_response_metadata()["usage"] is None


def test_fake_generation_metadata_omits_conflicting_total():
    response = run_generation(
        FakeChatCompletions(
            {
                "choices": [{"message": {"content": "a"}, "finish_reason": "stop"}],
                "usage": {
                    "input_tokens": 4,
                    "output_tokens": 2,
                    "total_tokens": 6,
                    "totalTokenCount": 9,
                },
            }
        ),
        _request(),
    )
    metadata = json.loads(json.dumps(response.to_provider_response_metadata()))
    assert metadata["usage"] == {"input_tokens": 4, "output_tokens": 2}


def test_partial_usage_keeps_unreported_counters_unknown():
    usage = normalize_token_usage({"completion_tokens": 7})
    assert usage == TokenUsage(input_tokens=None, output_tokens=7, total_tokens=None)
    assert usage.observed
    assert usage.to_provider_usage() == {"output_tokens": 7}


def test_reported_zero_is_kept_as_zero():
    usage = normalize_token_usage({"input_tokens": 0, "output_tokens": 0})
    assert usage == TokenUsage(0, 0, 0)
    assert usage.observed
    assert usage.to_provider_usage() == {
        "input_tokens": 0,
        "output_tokens": 0,
        "total_tokens": 0,
    }


@pytest.mark.parametrize(
    "make_payload", [dict, SimpleNamespace], ids=["mapping", "sdk"]
)
@pytest.mark.parametrize(
    "total_aliases, expected_total",
    [
        pytest.param({}, 6, id="absent"),
        pytest.param(
            {"total_tokens": None, "total_token_count": None, "totalTokenCount": None},
            6,
            id="all-null",
        ),
        pytest.param(
            {"total_tokens": None, "totalTokenCount": 9}, 9, id="null-and-valid"
        ),
        pytest.param({"total_tokens": 9, "totalTokenCount": 9}, 9, id="equal"),
        pytest.param({"total_tokens": 6, "totalTokenCount": 9}, None, id="conflicting"),
        pytest.param({"total_token_count": -1}, None, id="negative"),
        pytest.param({"totalTokenCount": True}, None, id="boolean"),
        pytest.param({"total_tokens": 6.0}, None, id="float"),
        pytest.param(
            {"total_tokens": 6, "totalTokenCount": "6"}, None, id="valid-and-string"
        ),
        pytest.param({"total_tokens": 5}, None, id="too-small"),
        pytest.param({"total_tokens": 0}, None, id="zero-too-small"),
    ],
)
def test_total_aliases_with_components(make_payload, total_aliases, expected_total):
    raw = make_payload(input_tokens=4, output_tokens=2, **total_aliases)
    assert normalize_token_usage(raw) == TokenUsage(4, 2, expected_total)


@pytest.mark.parametrize(
    "make_payload", [dict, SimpleNamespace], ids=["mapping", "sdk"]
)
def test_explicit_zero_total_with_missing_components(make_payload):
    usage = normalize_token_usage(make_payload(total_tokens=0))
    assert usage == TokenUsage(total_tokens=0)
    assert usage.to_provider_usage() == {"total_tokens": 0}


@pytest.mark.parametrize(
    "raw, expected",
    [
        (None, TokenUsage()),
        ({}, TokenUsage()),
        ("not usage", TokenUsage()),
        ({"input_tokens": -1, "output_tokens": 2}, TokenUsage(None, 2, None)),
        ({"input_tokens": True, "output_tokens": 2}, TokenUsage(None, 2, None)),
        ({"input_tokens": 3.0, "output_tokens": 2}, TokenUsage(None, 2, None)),
        ({"input_tokens": None, "output_tokens": 2}, TokenUsage(None, 2, None)),
        # Two aliases that disagree: unknown, not a guess.
        ({"input_tokens": 3, "prompt_tokens": 4}, TokenUsage(None, None, None)),
        # Two aliases that agree are one observation.
        ({"input_tokens": 3, "prompt_tokens": 3}, TokenUsage(3, None, None)),
        # A total smaller than its parts is inconsistent.
        (
            {"input_tokens": 5, "output_tokens": 5, "total_tokens": 3},
            TokenUsage(5, 5, None),
        ),
        # A total larger than its parts (e.g. hidden reasoning) is kept.
        (
            {"input_tokens": 5, "output_tokens": 5, "total_tokens": 30},
            TokenUsage(5, 5, 30),
        ),
        ({"total_tokens": 12}, TokenUsage(None, None, 12)),
    ],
)
def test_usage_normalization_edge_cases(raw, expected):
    assert normalize_token_usage(raw) == expected


def test_token_usage_rejects_invalid_counts():
    with pytest.raises(ValueError):
        TokenUsage(input_tokens=-1)
    with pytest.raises(ValueError):
        TokenUsage(output_tokens=True)


# ---------------------------------------------------------------------------
# Finish reason
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "raw, expected",
    [
        ("stop", FinishReason.STOP),
        ("end_turn", FinishReason.STOP),
        ("stop_sequence", FinishReason.STOP),
        ("STOP", FinishReason.STOP),
        ("completed", FinishReason.STOP),
        ("length", FinishReason.LENGTH),
        ("max_tokens", FinishReason.LENGTH),
        ("MAX_TOKENS", FinishReason.LENGTH),
        ("incomplete", FinishReason.LENGTH),
        ("content_filter", FinishReason.CONTENT_FILTER),
        ("SAFETY", FinishReason.CONTENT_FILTER),
        ("RECITATION", FinishReason.CONTENT_FILTER),
        ("tool_calls", FinishReason.TOOL_CALL),
        ("tool_use", FinishReason.TOOL_CALL),
        ("function_call", FinishReason.TOOL_CALL),
        ("refusal", FinishReason.REFUSAL),
        ("cancelled", FinishReason.CANCELLED),
        ("failed", FinishReason.ERROR),
        ("something_new", FinishReason.UNKNOWN),
        ("", FinishReason.UNKNOWN),
        (None, FinishReason.UNKNOWN),
        (3, FinishReason.UNKNOWN),
        (FinishReason.LENGTH, FinishReason.LENGTH),
    ],
)
def test_finish_reason_mapping(raw, expected):
    assert normalize_finish_reason(raw) is expected


def test_only_stop_counts_as_complete():
    assert FinishReason.STOP.complete
    assert not any(reason.complete for reason in FinishReason if reason is not FinishReason.STOP)


def test_fake_model_truncation_and_missing_reason():
    truncated = run_generation(
        FakeGenerateContent(
            {"candidates": [{"content": "partial", "finishReason": "MAX_TOKENS"}]}
        ),
        _request(),
    )
    assert truncated.finish_reason is FinishReason.LENGTH
    assert truncated.raw_finish_reason == "MAX_TOKENS"
    assert truncated.to_provider_response_metadata()["finish_reason"] == "length"

    missing = run_generation(
        FakeLocalChat({"message": {"content": "x"}}),
        _request(),
    )
    assert missing.finish_reason is FinishReason.UNKNOWN
    assert missing.to_provider_response_metadata()["finish_reason"] is None


# ---------------------------------------------------------------------------
# Error mapping
# ---------------------------------------------------------------------------


class RateLimitError(Exception):
    pass


class AuthenticationError(Exception):
    pass


class BadRequestError(Exception):
    pass


class APIConnectionError(Exception):
    pass


class ResourceExhausted(Exception):
    pass


class _StatusError(Exception):
    def __init__(self, message, status_code):
        super().__init__(message)
        self.status_code = status_code


class _ResponseError(Exception):
    def __init__(self, message, status):
        super().__init__(message)
        self.response = SimpleNamespace(status_code=status)


@pytest.mark.parametrize(
    "exc, kind, retryable",
    [
        (RateLimitError("slow down"), ProviderErrorKind.RATE_LIMIT, True),
        (ResourceExhausted("quota"), ProviderErrorKind.RATE_LIMIT, True),
        (AuthenticationError("bad credentials"), ProviderErrorKind.AUTHENTICATION, False),
        (BadRequestError("bad field"), ProviderErrorKind.INVALID_REQUEST, False),
        (
            BadRequestError("This model's maximum context length is 8192 tokens"),
            ProviderErrorKind.CONTEXT_LENGTH,
            False,
        ),
        (APIConnectionError("reset"), ProviderErrorKind.CONNECTION, True),
        (TimeoutError("deadline"), ProviderErrorKind.TIMEOUT, True),
        (ConnectionResetError("reset"), ProviderErrorKind.CONNECTION, True),
        (_StatusError("x", 401), ProviderErrorKind.AUTHENTICATION, False),
        (_StatusError("x", 403), ProviderErrorKind.PERMISSION, False),
        (_StatusError("x", 404), ProviderErrorKind.NOT_FOUND, False),
        (_StatusError("x", 429), ProviderErrorKind.RATE_LIMIT, True),
        (_StatusError("x", 503), ProviderErrorKind.SERVER, True),
        (_StatusError("context_length_exceeded", 400), ProviderErrorKind.CONTEXT_LENGTH, False),
        (_ResponseError("x", 500), ProviderErrorKind.SERVER, True),
        (_ResponseError("x", 422), ProviderErrorKind.INVALID_REQUEST, False),
        (RuntimeError("something odd"), ProviderErrorKind.UNKNOWN, False),
        (ValueError("parse failure"), ProviderErrorKind.UNKNOWN, False),
    ],
)
def test_error_mapping(exc, kind, retryable):
    mapped = map_provider_error(exc, provider="fake")
    assert isinstance(mapped, ProviderAdapterError)
    assert mapped.kind is kind
    assert mapped.retryable is retryable
    assert mapped.provider == "fake"
    assert mapped.error_type == type(exc).__name__
    record = mapped.to_record()
    assert record["kind"] == kind.value
    json.dumps(record)


def test_status_code_ignores_non_http_values():
    exc = _StatusError("x", True)
    exc.code = "E42"
    assert map_provider_error(exc).status_code is None


def test_run_generation_wraps_errors_and_keeps_cause():
    original = RateLimitError("429 from fake")
    adapter = FakeChatCompletions(error=original)
    with pytest.raises(ProviderAdapterError) as info:
        run_generation(adapter, _request())
    assert info.value.kind is ProviderErrorKind.RATE_LIMIT
    assert info.value.__cause__ is original
    assert info.value.provider == "fake-chat-completions"


def test_existing_adapter_error_passes_through():
    original = ProviderAdapterError(ProviderErrorKind.CONTENT_FILTER, "blocked")
    adapter = FakeMessages(error=original)
    with pytest.raises(ProviderAdapterError) as info:
        run_generation(adapter, _request())
    assert info.value is original
    assert info.value.provider == "fake-messages"


def test_error_messages_are_redacted_and_bounded():
    fake_key_text = "sk-" + "a" * 40
    mapped = map_provider_error(RuntimeError(f"bad key {fake_key_text} " + "x" * 2000))
    assert fake_key_text not in mapped.message
    assert len(mapped.message) < 600


def test_interrupts_are_not_wrapped():
    adapter = FakeChatCompletions(error=KeyboardInterrupt())
    with pytest.raises(KeyboardInterrupt):
        run_generation(adapter, _request())


def test_cancellation_maps_to_cancelled():
    cancel = threading.Event()

    class CancellingAdapter(FakeLocalChat):
        def generate_response(self, request, *, cancel_event=None):
            cancel.set()
            raise RuntimeError("local process stopped")

    with pytest.raises(ProviderAdapterError) as info:
        run_generation(CancellingAdapter(), _request(), cancel_event=cancel)
    assert info.value.kind is ProviderErrorKind.CANCELLED
    assert isinstance(info.value.__cause__, RuntimeError)

    adapter = FakeLocalChat({"message": {"content": "x"}})
    with pytest.raises(ProviderAdapterError) as info:
        run_generation(adapter, _request(), cancel_event=cancel)
    assert info.value.kind is ProviderErrorKind.CANCELLED
    assert adapter.calls == []


def test_non_response_return_is_malformed():
    class Broken(FakeLocalChat):
        def generate_response(self, request, *, cancel_event=None):
            return "plain text"

    with pytest.raises(ProviderAdapterError) as info:
        run_generation(Broken(), _request())
    assert info.value.kind is ProviderErrorKind.MALFORMED_RESPONSE


def test_fakes_satisfy_protocol():
    for cls in (FakeChatCompletions, FakeMessages, FakeGenerateContent, FakeLocalChat):
        assert isinstance(cls(), GenerationAdapter)
    assert isinstance(TextBackendAdapter(_FakeTextBackend()), GenerationAdapter)


# ---------------------------------------------------------------------------
# Existing text backends, including the Codex lane
# ---------------------------------------------------------------------------


class _FakeTextBackend:
    name = "fake-text"

    def __init__(self, text="out", metadata=None, error=None):
        self.text = text
        self.metadata = metadata
        self.error = error
        self.prompts: list[str] = []
        self.cancellable_calls = 0

    @property
    def provider_response_metadata(self):
        return self.metadata

    def generate(self, prompt, **kwargs):
        self.prompts.append(prompt)
        if self.error is not None:
            raise self.error
        return self.text

    def generate_cancellable(self, prompt, *, cancel_event, **kwargs):
        self.cancellable_calls += 1
        return self.generate(prompt, **kwargs)


def test_text_backend_without_metadata_reports_unknowns():
    backend = _FakeTextBackend(metadata=None)
    response = run_generation(TextBackendAdapter(backend), GenerationRequest(prompt="p"))
    assert response.text == "out"
    assert response.usage == TokenUsage()
    assert response.finish_reason is FinishReason.UNKNOWN
    assert response.to_provider_response_metadata() == {
        "usage": None,
        "finish_reason": None,
        "request_id": None,
        "response_id": None,
    }


def test_text_backend_uses_cancellable_path_when_given_event():
    backend = _FakeTextBackend()
    run_generation(
        TextBackendAdapter(backend),
        GenerationRequest(prompt="p"),
        cancel_event=threading.Event(),
    )
    assert backend.cancellable_calls == 1


def test_text_backend_refuses_fields_it_cannot_honor():
    adapter = TextBackendAdapter(_FakeTextBackend(), model="configured")
    with pytest.raises(ProviderAdapterError) as info:
        run_generation(adapter, GenerationRequest(prompt="p", max_output_tokens=10))
    assert info.value.kind is ProviderErrorKind.INVALID_REQUEST
    with pytest.raises(ProviderAdapterError) as info:
        run_generation(adapter, GenerationRequest(prompt="p", model="other"))
    assert info.value.kind is ProviderErrorKind.INVALID_REQUEST
    with pytest.raises(ProviderAdapterError) as info:
        run_generation(adapter, GenerationRequest(prompt="p", parameters={"temperature": 0.1}))
    assert info.value.kind is ProviderErrorKind.INVALID_REQUEST
    assert adapter.backend.prompts == []
    response = run_generation(adapter, GenerationRequest(prompt="p", model="configured"))
    assert response.model == "configured"


def test_text_backend_ignores_invalid_metadata():
    backend = _FakeTextBackend(metadata={"usage": {"input_tokens": -5}, "bogus": 1})
    response = run_generation(TextBackendAdapter(backend), GenerationRequest(prompt="p"))
    assert response.usage == TokenUsage()


def test_text_backend_non_text_is_malformed():
    backend = _FakeTextBackend(text=None)
    with pytest.raises(ProviderAdapterError) as info:
        run_generation(TextBackendAdapter(backend), GenerationRequest(prompt="p"))
    assert info.value.kind is ProviderErrorKind.MALFORMED_RESPONSE


def test_text_backend_requires_generate():
    with pytest.raises(TypeError):
        TextBackendAdapter(object())


def _codex_backend(tmp_path, monkeypatch, stdout: str, *, fail: bool = False):
    backend = CodexCLIBackend(
        model="gpt-5.6-luna",
        reasoning_effort="high",
        cwd=str(tmp_path),
        codex_home=str(tmp_path / "auth"),
    )

    def fake_generate(prompt, *, cancel_event):
        # Mirror what the real method records, without launching codex.
        backend._provider_response_metadata = _codex_json_metadata(stdout)
        if fail:
            raise RuntimeError("codex exec failed with exit code 1: boom")
        return "def solve(): ..."

    monkeypatch.setattr(backend, "_generate", fake_generate)
    return backend


def test_codex_backend_through_adapter_reports_observed_usage(tmp_path, monkeypatch):
    stdout = "\n".join(
        [
            json.dumps({"type": "thread.started"}),
            json.dumps(
                {
                    "type": "turn.completed",
                    "usage": {
                        "input_tokens": 120,
                        "cached_input_tokens": 100,
                        "output_tokens": 30,
                        "reasoning_output_tokens": 12,
                    },
                }
            ),
        ]
    )
    backend = _codex_backend(tmp_path, monkeypatch, stdout)
    adapter = TextBackendAdapter(backend, model="gpt-5.6-luna")
    response = run_generation(
        adapter, GenerationRequest(prompt="p", model="gpt-5.6-luna")
    )
    assert response.text == "def solve(): ..."
    assert response.provider == "codex-cli/gpt-5.6-luna"
    assert response.usage == TokenUsage(120, 30, 150)
    # Codex does not report a finish reason; the contract does not invent one.
    assert response.finish_reason is FinishReason.UNKNOWN
    # The backend's own interface is unchanged.
    assert backend.generate("p") == "def solve(): ..."


def test_codex_backend_without_usage_stays_unknown(tmp_path, monkeypatch):
    backend = _codex_backend(tmp_path, monkeypatch, "not json\n")
    response = run_generation(TextBackendAdapter(backend), GenerationRequest(prompt="p"))
    assert response.usage == TokenUsage()
    assert response.to_provider_response_metadata()["usage"] is None


def test_codex_backend_failure_maps_to_adapter_error(tmp_path, monkeypatch):
    backend = _codex_backend(tmp_path, monkeypatch, "", fail=True)
    with pytest.raises(ProviderAdapterError) as info:
        run_generation(TextBackendAdapter(backend), GenerationRequest(prompt="p"))
    assert info.value.kind is ProviderErrorKind.UNKNOWN
    assert info.value.error_type == "RuntimeError"
    assert isinstance(info.value.__cause__, RuntimeError)


def test_contract_module_imports_no_provider_sdk():
    import ast
    import inspect

    import libreevolve.llm.adapter_contract as module

    tree = ast.parse(inspect.getsource(module))
    imported = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported.update(alias.name.split(".")[0] for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            imported.add(node.module.split(".")[0])
    forbidden = {"openai", "anthropic", "google", "ollama", "httpx", "requests"}
    assert not imported & forbidden
