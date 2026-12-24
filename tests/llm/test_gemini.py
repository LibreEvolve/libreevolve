"""Offline tests for the Gemini backend.  No network, no live model calls.

Most tests inject a fake client and need no SDK.  Tests that check
compatibility with the real ``google-genai`` types skip when it is absent.
"""

from __future__ import annotations

import builtins
import enum
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from libreevolve.llm import gemini
from libreevolve.llm.base import LLMBackend
from libreevolve.llm.ensemble import LLMEnsemble, ProviderResponseError
from libreevolve.llm.gemini import (
    GeminiAPIError,
    GeminiBackend,
    GeminiConfigurationError,
    GeminiSDKMissingError,
    GeminiTimeoutError,
    GeminiTransportError,
    gemini_model_lane,
    validate_gemini_api_version,
    validate_gemini_model,
)

ROOT = Path(__file__).resolve().parents[2]
FAKE_MODEL = "gemini-fake-flash-0"
FAKE_PRO_MODEL = "gemini-fake-pro-0"
FAKE_KEY = "fake-gemini-test-key-0001"  # pragma: allowlist secret
OTHER_FAKE_KEY = "fake-google-test-key-0002"  # pragma: allowlist secret


# --------------------------------------------------------------------------
# Fakes
# --------------------------------------------------------------------------


class FinishReason(enum.Enum):
    STOP = "STOP"
    MAX_TOKENS = "MAX_TOKENS"
    SAFETY = "SAFETY"


def _response(
    text: str | None = "print('ok')",
    *,
    finish=FinishReason.STOP,
    parts=None,
    usage=(11, 7, 18),
    response_id="resp-fake-1",
):
    if parts is None:
        parts = [SimpleNamespace(text=text, thought=None, function_call=None, tool_call=None)]
    usage_metadata = None
    if usage is not None:
        usage_metadata = SimpleNamespace(
            prompt_token_count=usage[0],
            candidates_token_count=usage[1],
            total_token_count=usage[2],
            thoughts_token_count=None,
            cached_content_token_count=None,
        )
    return SimpleNamespace(
        candidates=[
            SimpleNamespace(finish_reason=finish, content=SimpleNamespace(parts=parts))
        ],
        usage_metadata=usage_metadata,
        response_id=response_id,
        model_version="fake-version",
        prompt_feedback=None,
    )


class FakeModels:
    def __init__(self, outcomes):
        self.outcomes = list(outcomes)
        self.calls: list[dict] = []

    def generate_content(self, *, model, contents, config):
        self.calls.append({"model": model, "contents": contents, "config": config})
        outcome = self.outcomes.pop(0)
        if isinstance(outcome, BaseException):
            raise outcome
        return outcome


class FakeClient:
    def __init__(self, *outcomes):
        self.models = FakeModels(outcomes)


class StatusError(Exception):
    def __init__(self, code: int, message: str = "fake failure"):
        super().__init__(f"{code} {message}")
        self.code = code
        self.message = message


class ReadTimeout(Exception):
    """Mimics httpx.ReadTimeout by name only."""


def _backend(*outcomes, sleeps=None, **kwargs):
    client = FakeClient(*outcomes)
    sleep = (lambda s: sleeps.append(s)) if sleeps is not None else (lambda s: None)
    kwargs.setdefault("model", FAKE_MODEL)
    return GeminiBackend(client=client, sleep=sleep, **kwargs), client


@pytest.fixture
def fake_genai(monkeypatch):
    """Replace the lazy SDK import with a recorder of Client kwargs."""
    created: list[dict] = []

    class Client:
        def __init__(self, **kwargs):
            created.append(kwargs)
            self.models = FakeModels([])

    module = SimpleNamespace(Client=Client)
    monkeypatch.setattr(gemini, "_lazy_import_genai", lambda: module)
    return created


@pytest.fixture
def real_genai():
    return pytest.importorskip("google.genai")


# --------------------------------------------------------------------------
# Optional dependency boundary
# --------------------------------------------------------------------------


def test_importing_module_does_not_load_sdk():
    code = (
        "import sys, libreevolve, libreevolve.llm.gemini\n"
        "assert 'google.genai' not in sys.modules, 'google.genai loaded eagerly'\n"
    )
    subprocess.run([sys.executable, "-c", code], check=True, cwd=ROOT)


def test_missing_sdk_raises_typed_error_with_install_hint(monkeypatch):
    real_import = builtins.__import__

    def blocked(name, globals=None, locals=None, fromlist=(), level=0):
        if name == "google.genai" or (name == "google" and "genai" in (fromlist or ())):
            raise ModuleNotFoundError("No module named 'google.genai'")
        return real_import(name, globals, locals, fromlist, level)

    monkeypatch.setattr(builtins, "__import__", blocked)
    with pytest.raises(GeminiSDKMissingError) as info:
        GeminiBackend(model=FAKE_MODEL, environ={"GEMINI_API_KEY": FAKE_KEY})
    assert "pip install 'libreevolve[providers]'" in str(info.value)
    assert isinstance(info.value, ImportError)
    assert FAKE_KEY not in str(info.value)


def test_injected_client_needs_no_sdk_or_key():
    backend, _ = _backend(_response())
    assert backend.credential_source == "injected_client"
    assert isinstance(backend, LLMBackend)
    assert backend.name == f"gemini/{FAKE_MODEL}"


# --------------------------------------------------------------------------
# API key precedence and client construction
# --------------------------------------------------------------------------


def test_gemini_api_key_takes_precedence_over_google_api_key(fake_genai):
    backend = GeminiBackend(
        model=FAKE_MODEL,
        environ={"GEMINI_API_KEY": FAKE_KEY, "GOOGLE_API_KEY": OTHER_FAKE_KEY},
    )
    assert fake_genai[0]["api_key"] == FAKE_KEY
    assert backend.credential_source == "GEMINI_API_KEY"


def test_google_api_key_is_fallback(fake_genai):
    backend = GeminiBackend(
        model=FAKE_MODEL,
        environ={"GEMINI_API_KEY": "  ", "GOOGLE_API_KEY": OTHER_FAKE_KEY},
    )
    assert fake_genai[0]["api_key"] == OTHER_FAKE_KEY
    assert backend.credential_source == "GOOGLE_API_KEY"


def test_explicit_api_key_wins_over_environment(fake_genai):
    backend = GeminiBackend(
        model=FAKE_MODEL, api_key=FAKE_KEY, environ={"GEMINI_API_KEY": OTHER_FAKE_KEY}
    )
    assert fake_genai[0]["api_key"] == FAKE_KEY
    assert backend.credential_source == "api_key"


def test_process_environment_is_default(fake_genai, monkeypatch):
    monkeypatch.delenv("GOOGLE_API_KEY", raising=False)
    monkeypatch.setenv("GEMINI_API_KEY", FAKE_KEY)
    GeminiBackend(model=FAKE_MODEL)
    assert fake_genai[0]["api_key"] == FAKE_KEY


def test_missing_key_raises_configuration_error(fake_genai):
    with pytest.raises(GeminiConfigurationError, match="GEMINI_API_KEY or GOOGLE_API_KEY"):
        GeminiBackend(model=FAKE_MODEL, environ={})
    assert fake_genai == []


def test_http_options_carry_api_version_and_timeout_ms(fake_genai):
    GeminiBackend(
        model=FAKE_MODEL, api_version="v1", timeout_sec=2.5, environ={"GEMINI_API_KEY": FAKE_KEY}
    )
    assert fake_genai[0]["http_options"] == {"api_version": "v1", "timeout": 2500}
    GeminiBackend(model=FAKE_MODEL, environ={"GEMINI_API_KEY": FAKE_KEY})
    assert fake_genai[1]["http_options"] == {"api_version": "v1beta"}


def test_key_never_appears_in_repr_metadata_or_defaults(fake_genai):
    backend = GeminiBackend(model=FAKE_MODEL, environ={"GEMINI_API_KEY": FAKE_KEY})
    surfaces = [
        repr(backend),
        str(backend.backend_defaults),
        str(backend.provider_profile),
        str(backend.client_context),
        str(backend.provider_response_metadata),
        str(vars(backend).get("_request_parameters")),
    ]
    assert all(FAKE_KEY not in text for text in surfaces)


def test_client_construction_failure_is_redacted(monkeypatch):
    class Client:
        def __init__(self, **kwargs):
            raise RuntimeError(f"bad key {kwargs['api_key']}")

    monkeypatch.setattr(gemini, "_lazy_import_genai", lambda: SimpleNamespace(Client=Client))
    with pytest.raises(GeminiConfigurationError) as info:
        GeminiBackend(model=FAKE_MODEL, environ={"GEMINI_API_KEY": FAKE_KEY})
    assert FAKE_KEY not in str(info.value)
    assert info.value.__cause__ is None


# --------------------------------------------------------------------------
# api_version and model lane validation
# --------------------------------------------------------------------------


@pytest.mark.parametrize("version", ["v1", "v1alpha", "v1beta"])
def test_supported_api_versions(version):
    assert validate_gemini_api_version(version) == version
    backend, _ = _backend(api_version=version)
    assert backend.api_version == version
    assert backend.provider_profile["api_version"] == version


@pytest.mark.parametrize("version", ["v2", "", "V1", None, 1])
def test_unsupported_api_versions_rejected(version):
    with pytest.raises(GeminiConfigurationError, match="api_version"):
        _backend(api_version=version)


@pytest.mark.parametrize(
    ("model", "lane"),
    [
        ("gemini-fake-flash-0", "flash"),
        ("models/gemini-fake-pro-0", "pro"),
        ("gemini-fake-flash-lite-0", "flash"),
        ("gemini-fake-0", "general"),
        ("gemini-fake-production-0", "general"),
    ],
)
def test_model_lane_inference(model, lane):
    assert gemini_model_lane(model) == lane
    assert validate_gemini_model(model) == (model, lane)


def test_configured_model_lane_must_match():
    backend, _ = _backend(model=FAKE_PRO_MODEL, model_lane="pro")
    assert backend.model_lane == "pro"
    assert backend.provider_profile["model_lane"] == "pro"
    with pytest.raises(GeminiConfigurationError, match="not the configured model_lane"):
        _backend(model=FAKE_PRO_MODEL, model_lane="flash")
    with pytest.raises(GeminiConfigurationError, match="model_lane must be one of"):
        _backend(model=FAKE_MODEL, model_lane="ultra")


@pytest.mark.parametrize(
    "model",
    ["gemini-fake-embedding-0", "imagen-fake-0", "veo-fake-0", "gemini-fake-flash-tts"],
)
def test_non_text_model_families_rejected(model):
    with pytest.raises(GeminiConfigurationError, match="not a text GenerateContent lane"):
        _backend(model=model)


@pytest.mark.parametrize("model", ["", "has space", "api_key=abc123", 42])
def test_unsafe_model_ids_rejected(model):
    with pytest.raises(GeminiConfigurationError, match="model"):
        _backend(model=model)


@pytest.mark.parametrize(
    "kwargs",
    [
        {"max_tokens": 0},
        {"timeout_sec": 0},
        {"timeout_sec": float("inf")},
        {"timeout_sec": True},
        {"provider_max_retries": -1},
        {"provider_max_retries": 11},
        {"retry_backoff_sec": -1},
        {"temperature": 3.0},
        {"top_p": 1.5},
        {"stop": []},
        {"stop": ["a", ""]},
        {"seed": 1.5},
        {"prompt_roles": {"mutation": {"tool": "x"}}},
    ],
)
def test_invalid_settings_raise_configuration_error(kwargs):
    with pytest.raises(GeminiConfigurationError):
        _backend(**kwargs)


def test_configuration_error_is_value_error():
    with pytest.raises(ValueError):
        _backend(max_tokens=0)


# --------------------------------------------------------------------------
# GenerateContent request shape and telemetry
# --------------------------------------------------------------------------


def test_generate_returns_text_and_records_usage():
    backend, client = _backend(_response("def f():\n    return 1\n"), max_tokens=256)
    assert backend.generate("improve f") == "def f():\n    return 1\n"
    call = client.models.calls[0]
    assert call["model"] == FAKE_MODEL
    assert call["contents"] == "improve f"
    assert call["config"] == {"max_output_tokens": 256}
    metadata = backend.provider_response_metadata
    assert metadata["usage"] == {"input_tokens": 11, "output_tokens": 7, "total_tokens": 18}
    assert metadata["finish_reason"] == "STOP"
    assert metadata["response_id"] == "resp-fake-1"
    assert metadata["adapter_retry"]["attempts"] == 1
    assert metadata["adapter_retry"]["failed_attempts"] == 0


def test_total_tokens_derived_when_missing():
    backend, _ = _backend(_response(usage=(5, 3, None)))
    backend.generate("p")
    assert backend.provider_response_metadata["usage"]["total_tokens"] == 8


def test_missing_usage_is_recorded_as_none():
    backend, _ = _backend(_response(usage=None))
    backend.generate("p")
    assert backend.provider_response_metadata["usage"] is None


def test_system_instruction_comes_from_prompt_roles():
    roles = {"mutation": {"system": "You edit code.", "developer": "Return a diff."}}
    backend, client = _backend(_response(), _response(), prompt_roles=roles)
    backend.generate("p", role="mutation")
    assert client.models.calls[0]["config"]["system_instruction"] == (
        "You edit code.\n\nReturn a diff."
    )
    backend.generate("p", role="judge")
    assert "system_instruction" not in client.models.calls[1]["config"]
    policy = backend.prompt_role_policy_for_role("mutation")
    assert policy["message_roles"] == ["system", "developer", "user"]


def test_request_parameters_map_to_generate_content_config():
    backend, client = _backend(
        _response(), temperature=0.2, top_p=0.9, stop="END", seed=7, max_tokens=64
    )
    backend.generate("p")
    assert client.models.calls[0]["config"] == {
        "max_output_tokens": 64,
        "temperature": 0.2,
        "top_p": 0.9,
        "stop_sequences": ["END"],
        "seed": 7,
    }
    assert backend.request_parameters["stop_sequences"] == ["END"]


def test_prompt_is_validated_before_any_call():
    backend, client = _backend()
    with pytest.raises(ValueError, match="non-empty"):
        backend.generate("   ")
    assert client.models.calls == []


def test_thought_parts_are_excluded_from_output():
    parts = [
        SimpleNamespace(text="thinking...", thought=True, function_call=None, tool_call=None),
        SimpleNamespace(text="answer", thought=None, function_call=None, tool_call=None),
    ]
    backend, _ = _backend(_response(parts=parts))
    assert backend.generate("p") == "answer"


# --------------------------------------------------------------------------
# Response-shape errors (not retried)
# --------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("response", "category"),
    [
        (_response(finish=FinishReason.SAFETY), "refusal"),
        (_response(finish=FinishReason.MAX_TOKENS), "incomplete"),
        (_response(finish="NEW_STATE"), "unsupported_completion_state"),
        (_response(text=""), "empty_text"),
        (
            _response(
                parts=[SimpleNamespace(text=None, thought=None, function_call={"n": 1}, tool_call=None)]
            ),
            "tool_call_only",
        ),
        (
            _response(
                parts=[SimpleNamespace(text="x", thought=None, function_call={"n": 1}, tool_call=None)]
            ),
            "mixed_content",
        ),
        (
            SimpleNamespace(
                candidates=[],
                usage_metadata=None,
                prompt_feedback=SimpleNamespace(block_reason="SAFETY"),
            ),
            "refusal",
        ),
        (SimpleNamespace(candidates=None, usage_metadata=None, prompt_feedback=None), "empty_response"),
    ],
)
def test_unusable_responses_raise_provider_response_error(response, category):
    backend, client = _backend(response, _response(), provider_max_retries=2)
    with pytest.raises(ProviderResponseError) as info:
        backend.generate("p")
    assert info.value.category == category
    assert len(client.models.calls) == 1


def test_usage_recorded_even_when_response_is_rejected():
    backend, _ = _backend(_response(finish=FinishReason.MAX_TOKENS, usage=(9, 64, 73)))
    with pytest.raises(ProviderResponseError):
        backend.generate("p")
    metadata = backend.provider_response_metadata
    assert metadata["usage"]["total_tokens"] == 73
    assert metadata["finish_reason"] == "MAX_TOKENS"


# --------------------------------------------------------------------------
# Bounded retries and typed errors
# --------------------------------------------------------------------------


def test_transient_server_error_is_retried_with_backoff():
    sleeps: list[float] = []
    backend, client = _backend(
        StatusError(503), StatusError(429), _response(), sleeps=sleeps, provider_max_retries=2
    )
    assert backend.generate("p") == "print('ok')"
    assert sleeps == [1.0, 2.0]
    retry = backend.provider_response_metadata["adapter_retry"]
    assert retry["attempts"] == 3
    assert retry["failed_attempts"] == 2
    assert [f["error_type"] for f in retry["failures"]] == ["StatusError", "StatusError"]


def test_retries_are_bounded():
    sleeps: list[float] = []
    backend, client = _backend(
        *[StatusError(500)] * 5, sleeps=sleeps, provider_max_retries=1
    )
    with pytest.raises(GeminiAPIError) as info:
        backend.generate("p")
    assert info.value.status_code == 500
    assert info.value.retryable is True
    assert len(client.models.calls) == 2
    assert sleeps == [1.0]
    assert backend.provider_response_metadata["adapter_retry"]["attempts"] == 2


def test_zero_retries_makes_one_attempt():
    backend, client = _backend(StatusError(503), _response(), provider_max_retries=0)
    with pytest.raises(GeminiAPIError):
        backend.generate("p")
    assert len(client.models.calls) == 1


@pytest.mark.parametrize("code", [400, 401, 403, 404])
def test_client_errors_are_not_retried(code):
    backend, client = _backend(StatusError(code), _response(), provider_max_retries=3)
    with pytest.raises(GeminiAPIError) as info:
        backend.generate("p")
    assert info.value.status_code == code
    assert info.value.retryable is False
    assert len(client.models.calls) == 1


def test_timeouts_raise_typed_timeout_after_retries():
    sleeps: list[float] = []
    backend, client = _backend(
        ReadTimeout("read timed out"),
        TimeoutError("slow"),
        sleeps=sleeps,
        provider_max_retries=1,
        timeout_sec=5,
    )
    with pytest.raises(GeminiTimeoutError) as info:
        backend.generate("p")
    assert isinstance(info.value, TimeoutError)
    assert info.value.timeout_sec == 5.0
    assert len(client.models.calls) == 2


def test_transport_errors_are_retried_then_typed():
    backend, client = _backend(
        ConnectionResetError("reset"), ConnectionError("down"), provider_max_retries=1
    )
    with pytest.raises(GeminiTransportError) as info:
        backend.generate("p")
    assert isinstance(info.value, ConnectionError)
    assert info.value.retryable is True
    assert len(client.models.calls) == 2


def test_unknown_errors_are_not_retried():
    backend, client = _backend(KeyError("boom"), _response(), provider_max_retries=3)
    with pytest.raises(GeminiAPIError) as info:
        backend.generate("p")
    assert info.value.retryable is False
    assert len(client.models.calls) == 1


def test_backoff_is_capped_and_can_be_disabled():
    assert gemini._backoff_delay(20.0, 3) == gemini.MAX_RETRY_BACKOFF_SEC
    sleeps: list[float] = []
    backend, _ = _backend(StatusError(503), _response(), sleeps=sleeps, retry_backoff_sec=0)
    backend.generate("p")
    assert sleeps == [0.0]


def test_api_key_is_redacted_from_errors(fake_genai):
    backend = GeminiBackend(
        model=FAKE_MODEL, environ={"GEMINI_API_KEY": FAKE_KEY}, sleep=lambda s: None
    )
    backend._client = FakeClient(
        StatusError(403, f"API key {FAKE_KEY} not valid"),
        RuntimeError(f"request failed for key={FAKE_KEY}"),
    )
    for _ in range(2):
        with pytest.raises(GeminiAPIError) as info:
            backend.generate("p")
        assert FAKE_KEY not in str(info.value)
        assert "[REDACTED]" in str(info.value)
        assert info.value.__cause__ is None
        assert FAKE_KEY not in str(backend.provider_response_metadata)


def test_metadata_resets_between_calls():
    backend, _ = _backend(_response(usage=(1, 2, 3)), StatusError(400))
    backend.generate("p")
    with pytest.raises(GeminiAPIError):
        backend.generate("p")
    metadata = backend.provider_response_metadata
    assert "usage" not in metadata
    assert metadata["adapter_retry"]["failed_attempts"] == 1


# --------------------------------------------------------------------------
# Ensemble integration
# --------------------------------------------------------------------------


def test_ensemble_consumes_gemini_usage_telemetry():
    backend, _ = _backend(_response(usage=(10, 20, 30)))
    ensemble = LLMEnsemble([backend])
    text, backend_index = ensemble.generate("improve this", role="mutation")
    assert text == "print('ok')"
    assert backend_index == 0
    record = ensemble.last_call
    assert record["usage"] == {"input_tokens": 10, "output_tokens": 20, "total_tokens": 30}
    assert record["finish_reason"] == "STOP"
    assert record["api_mode"] == "generate_content"
    assert record["backend_defaults"]["api_mode"] == "generate_content"
    assert record["backend_telemetry_diagnostics"] == []
    assert record["adapter_retry"]["attempts"] == 1


def test_ensemble_classifies_typed_errors():
    from libreevolve.llm.ensemble import _provider_failure_category

    assert _provider_failure_category(
        GeminiAPIError("x", status_code=429, retryable=True, error_type="E")
    ) == "rate_limit"
    assert _provider_failure_category(
        GeminiAPIError("x", status_code=503, retryable=True, error_type="E")
    ) == "provider_server_error"
    assert _provider_failure_category(GeminiTimeoutError("x", timeout_sec=1.0)) == "timeout"
    assert _provider_failure_category(
        GeminiTransportError("x", status_code=None, retryable=True, error_type="E")
    ) == "transport"


# --------------------------------------------------------------------------
# Real SDK compatibility (skipped when google-genai is not installed)
# --------------------------------------------------------------------------


def test_real_sdk_client_accepts_http_options(real_genai):
    backend = GeminiBackend(
        model=FAKE_MODEL,
        api_version="v1alpha",
        timeout_sec=3,
        environ={"GEMINI_API_KEY": FAKE_KEY},
    )
    assert isinstance(backend._client, real_genai.Client)


def test_real_sdk_types_accept_generated_config(real_genai):
    from google.genai import types

    roles = {"mutation": {"system": "sys"}}
    backend, _ = _backend(temperature=0.5, top_p=0.5, stop=["X"], seed=1, prompt_roles=roles)
    config = types.GenerateContentConfig(**backend._generate_config("mutation"))
    assert config.max_output_tokens == 4096
    assert config.stop_sequences == ["X"]
    assert config.seed == 1
    assert config.system_instruction == "sys"


def test_real_sdk_response_is_parsed(real_genai):
    from google.genai import types

    response = types.GenerateContentResponse(
        candidates=[
            types.Candidate(
                finish_reason=types.FinishReason.STOP,
                content=types.Content(role="model", parts=[types.Part(text="x = 1")]),
            )
        ],
        usage_metadata=types.GenerateContentResponseUsageMetadata(
            prompt_token_count=4, candidates_token_count=2, total_token_count=6
        ),
        response_id="fake-response",
    )
    backend, _ = _backend(response)
    assert backend.generate("p") == "x = 1"
    metadata = backend.provider_response_metadata
    assert metadata["usage"] == {"input_tokens": 4, "output_tokens": 2, "total_tokens": 6}
    assert metadata["finish_reason"] == "STOP"


def test_real_sdk_errors_are_classified(real_genai, fake_genai):
    from google.genai import errors

    server = errors.ServerError(503, {"error": {"message": "unavailable", "status": "UNAVAILABLE"}})
    client_err = errors.ClientError(
        400, {"error": {"message": f"API key {FAKE_KEY} invalid", "status": "INVALID_ARGUMENT"}}
    )
    backend = GeminiBackend(
        model=FAKE_MODEL,
        environ={"GEMINI_API_KEY": FAKE_KEY},
        provider_max_retries=2,
        sleep=lambda s: None,
    )
    client = backend._client = FakeClient(server, client_err)
    with pytest.raises(GeminiAPIError) as info:
        backend.generate("p")
    assert info.value.status_code == 400
    assert info.value.error_type == "ClientError"
    assert len(client.models.calls) == 2
    assert FAKE_KEY not in str(info.value)
