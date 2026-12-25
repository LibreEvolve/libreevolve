"""Offline tests for provider-reported vs locally estimated vs unknown usage (#331).

Every client here is a fake or a recorded response object; an autouse fixture
refuses socket connections so no test can reach a provider.
"""

from __future__ import annotations

import json
import random
import socket
from types import SimpleNamespace

import pytest

from libreevolve.llm import anthropic as anthropic_module
from libreevolve.llm.anthropic import AnthropicBackend, AnthropicBackendError
from libreevolve.llm.diagnostics_policy import validate_llm_provider_diagnostics_summary
from libreevolve.llm.ensemble import LLMEnsemble
from libreevolve.llm.openai import OpenAIBackend, OpenAIProviderError
from libreevolve.llm.usage_provenance import (
    BUDGET_ENFORCEMENT_BASIS,
    CHARS_PER_TOKEN_ESTIMATOR,
    CONFIGURED_PRICE_TABLE_VERSION,
    LOCAL_PROMPT_COUNTER_ESTIMATOR,
    LOCALLY_ESTIMATED,
    PROVIDER_REPORTED,
    UNKNOWN,
    USAGE_PROVENANCE_SCHEMA,
    UsageProvenanceTotals,
    usage_provenance_record,
    validate_usage_provenance_summary,
)

# A custom key without a known vendor prefix: only the adapter's exact-secret
# redaction (not the generic pattern redactor) can remove it.
CUSTOM_SECRET = "plainlocalsecretvalue0042"  # pragma: allowlist secret
RATE = {"cost_usd_per_million_tokens": 2.0}


@pytest.fixture(autouse=True)
def _no_network(monkeypatch):
    def refuse(*args, **kwargs):
        raise AssertionError("network access attempted in an offline test")

    monkeypatch.setattr(socket.socket, "connect", refuse)
    monkeypatch.setattr(socket, "create_connection", refuse)


class ScriptedBackend:
    """Fake backend that returns text and exposes recorded provider metadata."""

    def __init__(self, name: str, outcomes: list) -> None:
        self.name = name
        self._outcomes = list(outcomes)
        self._metadata: dict = {}

    def generate(self, prompt: str, **kwargs) -> str:
        outcome = self._outcomes.pop(0)
        if isinstance(outcome, BaseException):
            self._metadata = {}
            raise outcome
        text, usage = outcome
        self._metadata = {} if usage is None else {"usage": usage}
        return text

    @property
    def provider_response_metadata(self) -> dict:
        return dict(self._metadata)


def _records(ensemble: LLMEnsemble) -> list[dict]:
    return [r for r in ensemble.call_history if r.get("status") in {"ok", "error"}]


# -- per-call classification ---------------------------------------------------


def test_provider_reported_usage_and_configured_cost_estimate_are_labelled() -> None:
    record = usage_provenance_record(
        status="ok",
        usage={"input_tokens": 100, "output_tokens": 20, "total_tokens": 120},
        cost_estimate={"cost_microusd": 240},
        backend_metadata=RATE,
        prompt_chars=4000,
        output_chars=80,
    )
    assert record["schema"] == USAGE_PROVENANCE_SCHEMA
    assert record["token_basis"] == PROVIDER_REPORTED
    assert record["token_estimator"] is None
    assert (record["input_tokens"], record["output_tokens"], record["total_tokens"]) == (
        100,
        20,
        120,
    )
    # Cost is never provider-reported here: it is a configured price table.
    assert record["cost_basis"] == LOCALLY_ESTIMATED
    assert record["cost_token_basis"] == PROVIDER_REPORTED
    assert record["price_table"]["version"] == CONFIGURED_PRICE_TABLE_VERSION
    assert record["price_table"]["live_provider_pricing"] is False
    assert record["remote_billing"] == UNKNOWN
    assert record["budget_charged_tokens"] == 120
    assert record["budget_charged_cost_microusd"] == 240


def test_missing_usage_on_failure_is_unknown_not_estimated() -> None:
    record = usage_provenance_record(
        status="error",
        usage=None,
        cost_estimate=None,
        backend_metadata=RATE,
        prompt_chars=4000,
        output_chars=0,
    )
    assert record["token_basis"] == UNKNOWN
    assert record["total_tokens"] is None
    assert record["cost_basis"] == UNKNOWN
    assert record["cost_microusd"] is None
    assert record["remote_billing"] == UNKNOWN
    assert record["budget_charged_tokens"] == 0
    assert record["budget_charged_cost_microusd"] == 0


def test_missing_usage_on_success_is_estimated_and_labelled_as_estimate() -> None:
    record = usage_provenance_record(
        status="ok",
        usage=None,
        cost_estimate=None,
        backend_metadata=RATE,
        prompt_chars=400,
        output_chars=41,
    )
    assert record["token_basis"] == LOCALLY_ESTIMATED
    assert record["token_estimator"] == CHARS_PER_TOKEN_ESTIMATOR
    assert (record["input_tokens"], record["output_tokens"], record["total_tokens"]) == (
        100,
        11,
        111,
    )
    assert record["cost_basis"] == LOCALLY_ESTIMATED
    assert record["cost_token_basis"] == LOCALLY_ESTIMATED
    assert record["cost_microusd"] == 222
    # Estimates are never charged as if they were real usage.
    assert record["budget_charged_tokens"] == 0
    assert record["budget_charged_cost_microusd"] == 0


def test_local_prompt_counter_is_named_as_estimator() -> None:
    record = usage_provenance_record(
        status="ok",
        usage={},
        cost_estimate=None,
        backend_metadata={},
        prompt_chars=400,
        output_chars=8,
        prompt_provider_tokens=77,
    )
    assert record["token_basis"] == LOCALLY_ESTIMATED
    assert record["token_estimator"] == LOCAL_PROMPT_COUNTER_ESTIMATOR
    assert record["input_tokens"] == 77
    assert record["cost_basis"] == UNKNOWN
    assert record["price_table"] is None


def test_partial_provider_usage_stays_provider_reported_and_incomplete() -> None:
    record = usage_provenance_record(
        status="ok",
        usage={"input_tokens": 50},
        cost_estimate=None,
        backend_metadata=RATE,
        prompt_chars=200,
        output_chars=20,
    )
    assert record["token_basis"] == PROVIDER_REPORTED
    assert record["input_tokens"] == 50
    assert record["total_tokens"] is None
    assert record["token_usage_complete"] is False
    # No estimate is substituted for the missing provider fields.
    assert record["cost_basis"] == UNKNOWN


def test_derived_total_is_not_charged_matching_runtime_budget() -> None:
    record = usage_provenance_record(
        status="ok",
        usage={"input_tokens": 50, "output_tokens": 10},
        cost_estimate=None,
        backend_metadata={},
        prompt_chars=0,
        output_chars=0,
    )
    assert record["total_tokens"] == 60
    assert record["total_tokens_derived_from_input_plus_output"] is True
    assert record["budget_charged_tokens"] == 0


def test_provider_reported_cost_is_the_only_known_remote_billing() -> None:
    record = usage_provenance_record(
        status="ok",
        usage={"total_tokens": 10},
        cost_estimate={"cost_microusd": 20},
        backend_metadata=RATE,
        prompt_chars=0,
        output_chars=0,
        provider_cost_microusd=33,
    )
    assert record["cost_basis"] == PROVIDER_REPORTED
    assert record["cost_microusd"] == 33
    assert record["remote_billing"] == PROVIDER_REPORTED
    assert record["price_table"] is None


# -- ensemble integration: mixed runs and budget basis ---------------------------


def test_mixed_run_keeps_real_estimated_and_unknown_totals_separate() -> None:
    real = {"input_tokens": 100, "output_tokens": 20, "total_tokens": 120}
    backend = ScriptedBackend(
        "fake/mixed",
        [
            ("x" * 40, real),
            ("y" * 40, None),
            RuntimeError("transport dropped"),
            ("z" * 40, real),
        ],
    )
    ensemble = LLMEnsemble([backend], backend_metadata=[dict(RATE)])
    for _ in range(2):
        ensemble.generate("p" * 400)
    with pytest.raises(RuntimeError):
        ensemble.generate("p" * 400)
    ensemble.generate("p" * 400)

    records = _records(ensemble)
    assert [r["usage_provenance"]["token_basis"] for r in records] == [
        PROVIDER_REPORTED,
        LOCALLY_ESTIMATED,
        UNKNOWN,
        PROVIDER_REPORTED,
    ]
    # The estimate never leaks into the provider usage field.
    assert records[1]["usage"] is None

    summary = ensemble.usage_provenance_summary
    assert summary["calls"] == 4
    assert summary["tokens"][PROVIDER_REPORTED]["calls"] == 2
    assert summary["tokens"][PROVIDER_REPORTED]["total_tokens"] == 240
    assert summary["tokens"][LOCALLY_ESTIMATED]["calls"] == 1
    assert summary["tokens"][LOCALLY_ESTIMATED]["total_tokens"] == 110
    assert summary["tokens"][UNKNOWN]["calls"] == 1
    assert summary["tokens"][UNKNOWN]["total_tokens"] == 0
    assert summary["cost"][LOCALLY_ESTIMATED]["calls"] == 3
    assert summary["cost"][LOCALLY_ESTIMATED]["cost_microusd"] == 240 * 2 + 220
    assert summary["cost"][UNKNOWN]["calls"] == 1
    assert summary["cost"][PROVIDER_REPORTED]["calls"] == 0
    assert summary["remote_billing"] == UNKNOWN
    assert summary["token_estimators"] == {CHARS_PER_TOKEN_ESTIMATOR: 1}
    assert summary["price_table_versions"] == {CONFIGURED_PRICE_TABLE_VERSION: 3}
    assert validate_usage_provenance_summary(summary) == []


def test_budget_basis_states_what_runtime_enforcement_charges() -> None:
    real = {"input_tokens": 100, "output_tokens": 20, "total_tokens": 120}
    backend = ScriptedBackend("fake/basis", [("a" * 40, real), ("b" * 40, None)])
    ensemble = LLMEnsemble([backend], backend_metadata=[dict(RATE)])
    ensemble.generate("p" * 400)
    ensemble.generate("p" * 400)
    basis = ensemble.usage_provenance_summary["budget_enforcement_basis"]
    assert basis["token_budget_basis"] == PROVIDER_REPORTED
    assert basis["cost_budget_basis"] == LOCALLY_ESTIMATED
    assert basis["cost_budget_token_basis"] == PROVIDER_REPORTED
    assert basis["cost_budget_price_table_version"] == CONFIGURED_PRICE_TABLE_VERSION
    assert basis["locally_estimated_usage_charged"] is False
    assert basis["unknown_usage_charged"] is False
    assert basis["remote_billing_cap"] == "not_guaranteed"
    # Charged totals equal exactly what core/loop.py reads from the records.
    records = _records(ensemble)
    loop_tokens = sum(
        r["usage"]["total_tokens"] for r in records if isinstance(r.get("usage"), dict)
    )
    loop_cost = sum(
        r["cost_estimate"]["cost_microusd"]
        for r in records
        if isinstance(r.get("cost_estimate"), dict)
    )
    assert basis["charged_tokens"] == loop_tokens == 120
    assert basis["charged_cost_microusd"] == loop_cost == 240
    assert basis["uncharged_locally_estimated_token_calls"] == 1
    assert basis["uncharged_unknown_token_calls"] == 0


def test_provider_diagnostics_summary_carries_and_validates_provenance() -> None:
    backend = ScriptedBackend("fake/diag", [("a" * 8, {"total_tokens": 9})])
    ensemble = LLMEnsemble([backend], backend_metadata=[dict(RATE)])
    ensemble.generate("prompt")
    summary = ensemble.provider_diagnostics_summary
    assert summary["usage_provenance"]["tokens"][PROVIDER_REPORTED]["total_tokens"] == 9
    validation = validate_llm_provider_diagnostics_summary(summary)
    assert validation.issues == ()


def test_summary_validator_rejects_billing_overclaims() -> None:
    totals = UsageProvenanceTotals()
    totals.observe(
        usage_provenance_record(
            status="ok",
            usage={"total_tokens": 5},
            cost_estimate={"cost_microusd": 10},
            backend_metadata=RATE,
            prompt_chars=0,
            output_chars=0,
        )
    )
    summary = totals.summary()
    assert validate_usage_provenance_summary(summary) == []

    overclaim = json.loads(json.dumps(summary))
    overclaim["remote_billing"] = PROVIDER_REPORTED
    overclaim["budget_enforcement_basis"]["remote_billing_cap"] = "guaranteed"
    codes = {code for code, _ in validate_usage_provenance_summary(overclaim)}
    assert "usage_provenance_remote_billing_overclaim" in codes
    assert "usage_provenance_billing_cap_overclaim" in codes

    blurred = json.loads(json.dumps(summary))
    blurred["tokens"].pop(UNKNOWN)
    codes = {code for code, _ in validate_usage_provenance_summary(blurred)}
    assert "invalid_usage_provenance_tokens" in codes
    assert BUDGET_ENFORCEMENT_BASIS["remote_billing_cap"] == "not_guaranteed"


# -- real adapters with recorded responses ----------------------------------------


class _Endpoint:
    def __init__(self, outcomes):
        self.outcomes = list(outcomes)

    def create(self, **payload):
        outcome = self.outcomes.pop(0)
        if isinstance(outcome, BaseException):
            raise outcome
        return outcome


def _openai_client(*outcomes):
    return SimpleNamespace(
        chat=SimpleNamespace(completions=_Endpoint(outcomes)),
        responses=_Endpoint(()),
    )


def _chat_response(usage: bool):
    message = SimpleNamespace(content="patched code", refusal=None, tool_calls=None)
    return SimpleNamespace(
        id="chatcmpl-1",
        _request_id="req_1",
        choices=[SimpleNamespace(message=message, finish_reason="stop")],
        usage=SimpleNamespace(
            prompt_tokens=11,
            completion_tokens=7,
            total_tokens=18,
            prompt_tokens_details=SimpleNamespace(cached_tokens=0),
            completion_tokens_details=SimpleNamespace(reasoning_tokens=0),
        )
        if usage
        else None,
    )


def _openai_backend(client) -> OpenAIBackend:
    return OpenAIBackend(
        client=client,
        environ={"LOCAL_KEY": CUSTOM_SECRET},
        api_key_env="LOCAL_KEY",  # pragma: allowlist secret
        provider_max_retries=0,
        sleep=lambda _s: None,
        rng=random.Random(0),
    )


def test_openai_recorded_usage_and_missing_usage_through_ensemble() -> None:
    backend = _openai_backend(_openai_client(_chat_response(True), _chat_response(False)))
    ensemble = LLMEnsemble([backend], backend_metadata=[dict(RATE)])
    ensemble.generate("prompt")
    ensemble.generate("prompt")
    first, second = (r["usage_provenance"] for r in _records(ensemble))
    assert first["token_basis"] == PROVIDER_REPORTED
    assert first["total_tokens"] == 18
    assert second["token_basis"] == LOCALLY_ESTIMATED
    assert second["token_estimator"] == CHARS_PER_TOKEN_ESTIMATOR


def test_openai_unclassified_exception_echoing_key_is_redacted() -> None:
    leaky = RuntimeError(f"sdk internal failure with credential {CUSTOM_SECRET}")
    backend = _openai_backend(_openai_client(leaky))
    sink: list[dict] = []
    ensemble = LLMEnsemble([backend], provider_error_retention_mode="full")
    ensemble.set_call_record_sink(sink.append)
    with pytest.raises(OpenAIProviderError) as info:
        ensemble.generate("prompt")
    assert CUSTOM_SECRET not in str(info.value)
    assert "[REDACTED]" in str(info.value)
    assert info.value.sdk_error_type == "RuntimeError"
    assert info.value.__cause__ is None
    assert info.value.__suppress_context__ is True
    serialized = json.dumps(sink) + json.dumps(ensemble.call_history)
    assert CUSTOM_SECRET not in serialized
    assert sink and sink[-1]["usage_provenance"]["token_basis"] == UNKNOWN


def test_openai_clean_programming_error_still_propagates_unchanged() -> None:
    backend = _openai_backend(_openai_client(KeyError("bug")))
    with pytest.raises(KeyError):
        backend.generate("prompt")


def test_anthropic_unclassified_exception_echoing_key_is_redacted(monkeypatch) -> None:
    monkeypatch.setattr(
        anthropic_module,
        "_load_anthropic_sdk",
        lambda: SimpleNamespace(Anthropic=lambda **kwargs: None),
    )
    monkeypatch.setenv("LOCAL_ANTHROPIC_KEY", CUSTOM_SECRET)

    def create(**kwargs):
        raise RuntimeError(f"sdk internal failure with credential {CUSTOM_SECRET}")

    backend = AnthropicBackend(
        "fake-anthropic-model-for-tests",
        client=SimpleNamespace(messages=SimpleNamespace(create=create)),
        api_key_env="LOCAL_ANTHROPIC_KEY",  # pragma: allowlist secret
        provider_max_retries=0,
        sleep=lambda _d: None,
        seed=7,
    )
    sink: list[dict] = []
    ensemble = LLMEnsemble([backend], provider_error_retention_mode="full")
    ensemble.set_call_record_sink(sink.append)
    with pytest.raises(AnthropicBackendError) as info:
        ensemble.generate("prompt")
    assert CUSTOM_SECRET not in str(info.value)
    assert "[REDACTED]" in str(info.value)
    assert info.value.__cause__ is None
    assert CUSTOM_SECRET not in json.dumps(sink)
