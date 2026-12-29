"""Sampling and drift checks through adapters with offline SDKs only."""

from __future__ import annotations

from hashlib import sha256
from types import SimpleNamespace
from unittest.mock import Mock, call

import pytest

from libreevolve.llm.anthropic import AnthropicBackend
from libreevolve.llm.backend_registry import BUILTIN_BACKEND_TYPES
from libreevolve.llm.codex_cli import CodexCLIBackend
from libreevolve.llm.gemini import GeminiBackend
from libreevolve.llm.ollama import OllamaBackend
from libreevolve.llm.openai import OpenAIBackend
from libreevolve.llm.provider_metadata import MAX_PROVIDER_DIAGNOSTIC_STRING_CHARS
from libreevolve.llm.seed_semantics import SEED_SEMANTICS, probe_repeated_call_reproducibility
from tests.llm.provider_fakes import ProviderFakes, offline_providers  # noqa: F401


def test_resolved_mode_matrix() -> None:
    assert {provider for provider, _ in SEED_SEMANTICS} == set(BUILTIN_BACKEND_TYPES)
    assert {
        route: (row.support, row.request_path, row.capture_field)
        for route, row in SEED_SEMANTICS.items()
    } == {
        ("openai", "chat_completions"): ("best_effort", "seed", "system_fingerprint"),
        ("openai", "responses"): ("unsupported", None, None),
        ("anthropic", "messages"): ("unsupported", None, None),
        ("gemini", "generate_content"): ("best_effort", "config.seed", "model_version"),
        ("ollama", "chat"): ("best_effort", "options.seed", None),
        ("codex", None): ("unsupported", None, None),
    }


def test_chat_repeats_identical_seeded_request(offline_providers: ProviderFakes) -> None:
    backend = OpenAIBackend(api_mode="chat", seed=0)
    result = probe_repeated_call_reproducibility(backend, "same input", seed=0)
    requests = offline_providers.requests["openai"]
    assert requests == [requests[0]] * 3
    assert requests[0]["seed"] == result.request_seed == 0
    assert requests[0]["messages"][-1]["content"] == "same input"
    assert result.exact_match_rate == 1.0
    assert result.capture_field == "system_fingerprint"
    assert result.capture_sha256 == (sha256(b"fp_fake").hexdigest(),) * 3
    assert result.drift is False
    assert "same input" not in repr(result) and "openai reply" not in repr(result)


@pytest.mark.parametrize(
    ("suffixes", "expected"),
    [(("a", "b", "a"), True), (("a", None, "a"), None), (("a", None, "b"), True)],
)
def test_fingerprint_drift_independent_of_output_and_display_truncation(
    offline_providers: ProviderFakes,
    suffixes: tuple[str | None, ...],
    expected: bool | None,
) -> None:
    client = offline_providers.openai_sdk().OpenAI()
    create = client.chat.completions.create
    fingerprints = iter(suffixes)

    def respond(**kwargs: object) -> SimpleNamespace:
        response = create(**kwargs)
        suffix = next(fingerprints)
        prefix = "x" * MAX_PROVIDER_DIAGNOSTIC_STRING_CHARS
        response.system_fingerprint = None if suffix is None else prefix + suffix
        return response

    client.chat.completions.create = respond
    result = probe_repeated_call_reproducibility(OpenAIBackend(client=client, seed=7), "test")
    assert result.request_seed == 7 and result.requested_seed is None
    assert result.exact_match_rate == 1.0
    assert result.drift is expected


@pytest.mark.parametrize(
    ("texts", "match_rate"),
    [(["alpha"] * 4, 1.0), (["alpha", "alpha ", "alpha", "ALPHA"], 1 / 3)],
)
def test_ollama_exact_text_not_normalized_or_inferred_from_seed(
    offline_providers: ProviderFakes,
    monkeypatch: pytest.MonkeyPatch,
    texts: list[str],
    match_rate: float,
) -> None:
    sdk = offline_providers.ollama_sdk()
    chat = sdk.Client.chat
    replies = iter(texts)

    def respond(client: object, **kwargs: object) -> dict:
        offline_providers.replies["ollama"] = next(replies)
        return chat(client, **kwargs)

    monkeypatch.setattr(sdk.Client, "chat", respond)
    monkeypatch.setattr("libreevolve.llm.ollama._load_ollama_sdk", lambda: sdk)
    backend = OllamaBackend(host="http://localhost:11434", seed=11)
    result = probe_repeated_call_reproducibility(backend, "test", n_repeats=4, seed=11)
    requests = offline_providers.requests["ollama"]
    assert requests == [requests[0]] * 4
    assert requests[0]["options"]["seed"] == 11 and "seed" not in requests[0]
    assert result.exact_match_rate == match_rate
    assert result.capture_field is None and result.drift is None


def test_gemini_captures_version_not_fingerprint(offline_providers: ProviderFakes) -> None:
    backend = GeminiBackend("gemini-2.5-flash", seed=19)
    result = probe_repeated_call_reproducibility(backend, "test", n_repeats=2, seed=19)
    assert [r["config"]["seed"] for r in offline_providers.requests["gemini"]] == [19, 19]
    assert result.capture_field == "model_version"
    assert result.capture_sha256 == (sha256(b"fake-version").hexdigest(),) * 2
    assert result.drift is False


def test_unsupported_messages_seed_is_not_retry_jitter(offline_providers: ProviderFakes) -> None:
    backend = AnthropicBackend("claude-test", seed=23)
    with pytest.warns(UserWarning, match="sampling seed unsupported") as warnings:
        result = probe_repeated_call_reproducibility(backend, "test", seed=23)
    assert len(warnings) == 1
    assert result.requested_seed == 23 and result.request_seed is None
    assert len(offline_providers.requests["anthropic"]) == 3
    assert all("seed" not in request for request in offline_providers.requests["anthropic"])


def test_responses_warns_and_omits_seed(offline_providers: ProviderFakes) -> None:
    part = SimpleNamespace(type="output_text", text="ok")
    message = SimpleNamespace(type="message", role="assistant", status="completed", content=[part])
    create = Mock(return_value=SimpleNamespace(status="completed", output=[message]))
    client = SimpleNamespace(responses=SimpleNamespace(create=create))
    backend = OpenAIBackend(api_mode="responses", client=client)
    with pytest.warns(UserWarning, match="sampling seed unsupported"):
        result = probe_repeated_call_reproducibility(backend, "test", seed=1)
    assert result.request_seed is None and result.drift is None
    assert create.call_count == 3 and all("seed" not in c.kwargs for c in create.call_args_list)


def test_codex_warns_without_seed_kwarg_or_subprocess(monkeypatch: pytest.MonkeyPatch) -> None:
    backend = CodexCLIBackend()
    generate = Mock(return_value="ok")
    monkeypatch.setattr(backend, "generate", generate)
    with pytest.warns(UserWarning, match="sampling seed unsupported"):
        result = probe_repeated_call_reproducibility(backend, "test", seed=0)
    assert result.provider == "codex" and result.request_seed is None
    assert generate.call_args_list == [call("test")] * 3


def test_probe_stops_at_first_backend_error(offline_providers: ProviderFakes) -> None:
    backend = OpenAIBackend(seed=3)
    generate = Mock(side_effect=["first", RuntimeError("backend failed"), "third"])
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(backend, "generate", generate)
        with pytest.raises(RuntimeError, match="backend failed"):
            probe_repeated_call_reproducibility(backend, "test", seed=3)
    assert generate.call_count == 2


@pytest.mark.parametrize(
    "kwargs",
    [{"n_repeats": 1}, {"n_repeats": True}, {"seed": False}, {"seed": 2**63}, {"seed": 9}],
)
def test_invalid_or_unconfigured_seed_fails_before_calls(
    offline_providers: ProviderFakes, kwargs: dict[str, int],
) -> None:
    with pytest.raises(ValueError, match="seed|n_repeats"):
        probe_repeated_call_reproducibility(OpenAIBackend(), "test", **kwargs)
    assert not offline_providers.requests["openai"]


@pytest.mark.parametrize("provider", ["ollama", "gemini"])
@pytest.mark.parametrize("assert_seed", [None, 19])
def test_probe_ignores_unrelated_telemetry_limits(
    offline_providers: ProviderFakes, provider: str, assert_seed: int | None,
) -> None:
    stop = "x" * 201
    if provider == "ollama":
        backend = OllamaBackend(seed=19, stop=[stop])
        stop_field = "options"
    else:
        backend = GeminiBackend("gemini-2.5-flash", seed=19, stop=[stop])
        stop_field = "config"
    result = probe_repeated_call_reproducibility(backend, "test", n_repeats=2, seed=assert_seed)
    assert result.request_seed == 19
    requests = offline_providers.requests[provider]
    assert len(requests) == 2
    assert all(stop in request[stop_field].values() or [stop] in request[stop_field].values()
               for request in requests)
