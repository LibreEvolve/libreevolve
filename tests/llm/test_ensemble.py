"""End-to-end offline ensemble test over several registry-built providers."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from libreevolve.core.config import Config
from libreevolve.llm.backend_registry import build_registry_backends
from libreevolve.llm.ensemble import LLMEnsemble, build_llm
from tests.llm.provider_fakes import FAKE_PROVIDER_KEY, offline_providers  # noqa: F401

SPECS = [
    {"type": "anthropic", "model": "claude-fake", "temperature": 0.4, "stop": ["END"],
     "provider_max_retries": 0, "role": "mutation"},
    {"type": "openai", "model": "gpt-4.1", "temperature": 0.7, "seed": 5,
     "base_url": "https://llm.example.test/v1", "provider_max_retries": 0, "role": "mutation"},
    {"type": "ollama", "model": "llama3.1", "temperature": 0.2, "seed": 9,
     "host": "http://localhost:11434", "provider_max_retries": 0, "role": "mutation"},
    {"type": "gemini", "model": "gemini-2.5-flash", "top_p": 0.8,
     "api_version": "v1beta", "provider_max_retries": 0, "role": "analysis"},
]
PROMPT_ROLES = {
    "mutation": {"system": "Return a SEARCH/REPLACE diff."},
    "analysis": {"system": "Summarize the failure."},
}


def _ensemble(**kwargs) -> LLMEnsemble:
    backends, metadata = build_registry_backends(SPECS, prompt_roles=PROMPT_ROLES)
    return LLMEnsemble(
        backends,
        backend_metadata=metadata,
        role_scheduler_scope="role_scoped",
        role_backend_indices={"mutation": [0, 1, 2], "analysis": [3]},
        fallback=False,
        **kwargs,
    )


@pytest.mark.parametrize(("strategy", "strong_calls"), [
    ("ucb1", 9),
    ("sliding_ucb", 9),
    ("lane_schedule", 2),
])
def test_build_llm_routes_fast_and_strong_backends_from_config(
    offline_providers, strategy: str, strong_calls: int
) -> None:
    config = Config(
        backends=[
            {"type": "anthropic", "model": "claude-fake", "role": "strong"},
            {"type": "openai", "model": "gpt-4.1", "role": "fast"},
        ],
        ensemble_strategy=strategy,
        ensemble_explore_coeff=0.0,
        max_llm_calls=10,
        max_llm_provider_attempts=10,
    )
    ensemble = build_llm(config)

    # After trying both backends, greedy UCB keeps choosing the rewarded one.
    # The lane scheduler must still reserve 80% of calls for the fast backend.
    for _ in range(10):
        _, idx = ensemble.generate("improve f()", role="mutation")
        ensemble.record_reward(idx, 0.25 if idx == 0 else 0.0, ensemble.last_call["id"])

    assert ensemble.last_call["scheduler_policy"]["strategy"] == strategy
    assert len(offline_providers.requests["anthropic"]) == strong_calls
    assert len(offline_providers.requests["openai"]) == 10 - strong_calls


def test_mixed_provider_ensemble_routes_roles_and_learns_from_rewards(offline_providers):
    ensemble = _ensemble(selection_seed=1234)
    replies = offline_providers.replies

    # UCB1 explores every mutation backend once before exploiting.
    first_round = []
    for _ in range(3):
        text, idx = ensemble.generate("improve f()", role="mutation")
        first_round.append(idx)
        assert text == replies[SPECS[idx]["type"]]
        # Reward only the OpenAI backend.
        ensemble.record_reward(idx, 1.0 if idx == 1 else 0.0, ensemble.last_call["id"])
    assert sorted(first_round) == [0, 1, 2]

    # With equal visit counts, the rewarded backend now wins every time.
    for _ in range(3):
        text, idx = ensemble.generate("improve f()", role="mutation")
        assert idx == 1 and text == replies["openai"]
        ensemble.record_reward(idx, 1.0, ensemble.last_call["id"])

    # The analysis role is routed only to Gemini and never perturbs mutation stats.
    text, idx = ensemble.generate("why did it fail?", role="analysis")
    assert (text, idx) == (replies["gemini"], 3)

    state = ensemble.scheduler_state
    # Only reward-accounted roles (default: mutation) feed the shared bandit.
    assert state["counts"] == [1, 4, 1, 0]
    assert state["wins"] == [0.0, 4.0, 0.0, 0.0]
    assert state["role_scheduler_state"]["mutation"]["counts"] == [1, 4, 1, 0]
    assert state["role_accounting"]["analysis"]["calls"] == 1
    assert len(offline_providers.requests["openai"]) == 4
    assert len(offline_providers.requests["gemini"]) == 1

    # Configured role instructions reach each provider in its own format.
    anthropic_request = offline_providers.requests["anthropic"][0]
    assert anthropic_request["system"] == PROMPT_ROLES["mutation"]["system"]
    assert anthropic_request["temperature"] == 0.4
    assert anthropic_request["stop_sequences"] == ["END"]
    openai_request = offline_providers.requests["openai"][0]
    assert openai_request["temperature"] == 0.7 and openai_request["seed"] == 5
    assert openai_request["messages"][0] == {
        "role": "system", "content": PROMPT_ROLES["mutation"]["system"],
    }
    ollama_request = offline_providers.requests["ollama"][0]
    assert ollama_request["options"]["temperature"] == 0.2
    assert ollama_request["options"]["seed"] == 9


def test_call_records_carry_provider_telemetry_without_diagnostics(offline_providers):
    ensemble = _ensemble()
    records = {}
    for _ in range(3):
        _, idx = ensemble.generate("improve f()", role="mutation")
        records[idx] = ensemble.last_call
    _, idx = ensemble.generate("why?", role="analysis")
    records[idx] = ensemble.last_call

    for record in records.values():
        assert record["status"] == "ok"
        assert record["backend_telemetry_diagnostics"] == []
        assert record["usage"]["total_tokens"] > 0
        assert record["prompt_role_policy"]["policy"] == "configured_structured_messages"
        assert FAKE_PROVIDER_KEY not in repr(record)

    assert records[0]["backend_name"] == "anthropic/claude-fake"
    assert records[0]["request_parameters"] == {"temperature": 0.4, "stop_sequences": ["END"]}
    # OpenAI's sampling_parameters seam (#580) is recorded as request_parameters.
    assert records[1]["request_parameters"] == {"temperature": 0.7, "seed": 5}
    assert records[1]["client_context"] == {"base_url": "https://llm.example.test/v1"}
    assert records[1]["backend_defaults"]["api_mode"] == "chat_completions"
    assert records[2]["request_parameters"] == {"temperature": 0.2, "seed": 9}
    assert records[2]["client_context"] == {"host": "http://localhost:11434"}
    assert records[3]["request_parameters"] == {"top_p": 0.8}
    assert records[3]["client_context"] == {"api_version": "v1beta"}
    assert records[3]["provider_profile"]["model_lane"]
    assert records[3]["provider_profile"]["api_version"] == "v1beta"
    assert records[3]["provider_profile"]["credential_source"] == "GEMINI_API_KEY"
    assert records[0]["provider_profile"] == {}


def test_seeded_selection_snapshot_and_restore_across_providers(offline_providers):
    first = _ensemble(selection_seed=99)
    for _ in range(4):
        _, idx = first.generate("p", role="mutation")
        first.record_reward(idx, 0.5, first.last_call["id"])
    snapshot = first.scheduler_state
    fingerprint = first.reward_state_fingerprint

    resumed = _ensemble(selection_seed=99)
    resumed.restore_scheduler_state(snapshot)
    # A resumed run uses its own call-id namespace, as the loop does on resume.
    resumed.set_call_id_namespace("resume-1")
    assert resumed.reward_state_fingerprint == fingerprint
    expected = [first.generate("p", role="mutation")[1] for _ in range(3)]
    observed = [resumed.generate("p", role="mutation")[1] for _ in range(3)]
    assert observed == expected


def test_failed_provider_is_classified_and_does_not_get_reward(offline_providers, monkeypatch):
    ensemble = _ensemble()
    backend = ensemble.backends[2]

    class DownClient:
        def chat(self, **_kwargs):
            raise ConnectionError("connection refused")

    monkeypatch.setattr(backend, "_client", DownClient())
    seen = set()
    for _ in range(3):
        try:
            _, idx = ensemble.generate("p", role="mutation")
        except Exception:
            idx = ensemble.last_call["backend_idx"]
            assert ensemble.last_call["provider_failure_category"] == "transport"
        seen.add(idx)
    assert seen == {0, 1, 2}
    assert ensemble.scheduler_state["wins"][2] == 0.0


def test_build_llm_keeps_custom_backends_closed_without_allowlist(offline_providers):
    config = SimpleNamespace(
        backends=[{"type": "custom", "import_path": "pkg.mod:Backend"}],
        llm_prompt_roles={},
        ensemble_explore_coeff=1.0,
        ensemble_strategy="ucb1",
        llm_max_retries=0,
        llm_max_call_attempts=1,
        llm_fallback=False,
        llm_max_response_chars=1000,
        llm_call_history_max=10,
        llm_call_timeout_sec=None,
        provider_response_retention_mode="hash_only",
        provider_error_retention_mode="redacted",
        prompt_max_chars=None,
        prompt_max_estimated_tokens=None,
        llm_reward_accounted_roles=["mutation"],
        llm_role_scheduler_scope="shared",
        llm_role_call_limits={},
        llm_role_backend_indices={},
        llm_role_failure_quarantine_after={},
    )
    from libreevolve.llm.backend_registry import CustomBackendNotAllowedError

    with pytest.raises(CustomBackendNotAllowedError):
        build_llm(config)
