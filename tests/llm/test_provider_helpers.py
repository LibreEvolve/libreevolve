"""Offline contracts for provider helpers and adapter-specific error mapping."""

from __future__ import annotations

import random
from unittest.mock import Mock

import pytest

from libreevolve.llm.gemini import GeminiAPIError, GeminiBackend, GeminiConfigurationError
from libreevolve.llm.ollama import OllamaBackend, OllamaModelNotFoundError, OllamaRequestError
from libreevolve.llm.provider_helpers import (
    classify_http_status_failure,
    compute_backoff_delay,
    redact_provider_secret,
    resolve_env_api_key,
)


def test_key_precedence_and_source() -> None:
    names = ("FIRST", "SECOND")
    env = {"SECOND": " fallback ", "FIRST": " primary "}
    assert resolve_env_api_key(" direct ", env, provider="demo", env_names=names) == (
        "direct", "api_key"
    )
    assert resolve_env_api_key(None, env, provider="demo", env_names=names) == ("primary", "FIRST")
    env["FIRST"] = "  "
    assert resolve_env_api_key(None, env, provider="demo", env_names=names) == ("fallback", "SECOND")
    with pytest.raises(ValueError, match="set FIRST or SECOND"):
        resolve_env_api_key(None, {}, provider="demo", env_names=names)


def test_invalid_explicit_key_does_not_fall_back_to_environment() -> None:
    with pytest.raises(GeminiConfigurationError, match="api_key must be a non-empty string"):
        GeminiBackend("gemini-flash", api_key="  ", environ={"GEMINI_API_KEY": "unused"})  # pragma: allowlist secret


def test_backoff_is_exact_unless_given_a_run_local_rng() -> None:
    state = random.getstate()
    rng = random.Random(42)
    reference = random.Random(42)
    assert compute_backoff_delay(0, 3, cap=5, rng=rng) == 0
    for attempt, ceiling in enumerate((1.5, 3.0, 5.0, 5.0)):
        assert compute_backoff_delay(1.5, attempt, cap=5) == ceiling
        assert compute_backoff_delay(1.5, attempt, cap=5, rng=rng) == reference.uniform(0, ceiling)
    assert random.getstate() == state


def test_redaction_replaces_known_values_then_applies_pattern_rules() -> None:
    assert redact_provider_secret("ab / ab / password=sample", ("", "ab")) == (
        "[REDACTED] / [REDACTED] / password=[REDACTED]"
    )


@pytest.mark.parametrize("status", [408, 429, 500, 502, 503, 504])
def test_transient_statuses(status: int) -> None:
    assert classify_http_status_failure(status) == (status, True)


@pytest.mark.parametrize("status", [100, 400, 404, 501, 599])
def test_other_http_statuses_are_preserved_without_retry(status: int) -> None:
    assert classify_http_status_failure(status) == (status, False)


@pytest.mark.parametrize("status", [None, True, "429", 503.0, 99, 600, []])
def test_non_http_values_are_not_coerced(status: object) -> None:
    assert classify_http_status_failure(status) == (None, False)


@pytest.mark.parametrize(("code", "expected"), [(400, 400), (999, 503)])
def test_gemini_prefers_valid_code_over_status_code(code: int, expected: int) -> None:
    class FakeError(Exception):
        code: int
        status_code = 503

    error = FakeError()
    error.code = code
    client = Mock()
    client.models.generate_content.side_effect = error
    backend = GeminiBackend("gemini-flash", client=client, provider_max_retries=0)
    with pytest.raises(GeminiAPIError) as caught:
        backend.generate("prompt")
    assert caught.value.status_code == expected
    assert caught.value.retryable is (expected == 503)


@pytest.mark.parametrize("status", [404, 503, -1])
def test_ollama_sdk_error_mapping_without_sdk(status: int, monkeypatch: pytest.MonkeyPatch) -> None:
    class ResponseError(Exception):
        __module__ = "ollama"
        status_code = status
        error = "proxy zz; Authorization: Basic sample"

    client = Mock()
    client.chat.side_effect = ResponseError()
    sleeps: list[float] = []
    monkeypatch.setattr("libreevolve.llm.ollama.time.sleep", sleeps.append)
    backend = OllamaBackend(
        client=client, environ={}, headers={"X-Proxy": "zz"}, provider_max_retries=1
    )
    with pytest.raises(OllamaRequestError) as caught:
        backend.generate("prompt")
    error = caught.value
    assert type(error) is (OllamaModelNotFoundError if status == 404 else OllamaRequestError)
    assert error.status_code == (None if status == -1 else status)
    assert error.retryable is (status == 503)
    assert sleeps == ([1.0] if status == 503 else [])
    assert "zz" not in str(error) and "sample" not in str(error)
    assert "[REDACTED]" in str(error)
    if status == -1:
        assert "HTTP -1" in str(error)
