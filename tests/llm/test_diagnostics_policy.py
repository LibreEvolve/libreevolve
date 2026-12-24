"""Offline tests for provider diagnostics validation and redaction.

Summaries come from a real ``LLMEnsemble`` over fake backends; sockets are
blocked for the whole module, so no provider can be reached.
"""

from __future__ import annotations

import copy
import hashlib
import json
import socket
from pathlib import Path

import pytest

from libreevolve.llm.diagnostics_policy import (
    FORBIDDEN_EXACT_KEYS,
    LLM_PROVIDER_DIAGNOSTICS_VALIDATION_SCHEMA,
    REDACTED_HOST_PLACEHOLDER,
    REDACTED_PLACEHOLDER,
    contains_internal_host,
    find_sensitive_material,
    is_forbidden_key,
    redact_sensitive_value,
    redact_text,
    render_llm_provider_diagnostics_summary,
    sensitive_material_policy_record,
    validate_llm_provider_diagnostics_summary,
)
from libreevolve.llm.ensemble import LLMEnsemble

SYNTHETIC_OPENAI_KEY = "sk-proj-FAKEdiagnosticsFIXTURE0123456789"  # pragma: allowlist secret
SYNTHETIC_ANTHROPIC_KEY = "sk-ant-FAKEdiagnosticsFIXTURE0123456789"  # pragma: allowlist secret
SYNTHETIC_GITHUB_TOKEN = "ghp_FAKEdiagnosticsFIXTURE0123456789abcd"  # pragma: allowlist secret
SYNTHETIC_BEARER = "Authorization: Bearer fixture-bearer-value-123"  # pragma: allowlist secret
SYNTHETIC_ASSIGNMENT = "api_key=diagnostics-fixture-not-real"  # pragma: allowlist secret
SECRET_TEXTS = (
    SYNTHETIC_OPENAI_KEY,
    SYNTHETIC_ANTHROPIC_KEY,
    SYNTHETIC_GITHUB_TOKEN,
    SYNTHETIC_BEARER,
    SYNTHETIC_ASSIGNMENT,
)
INTERNAL_HOSTS = (
    "gpu01.corp.internal",
    "llm-gateway.lan",
    "inference.svc",
    "build.local",
    "10.1.2.3",
    "localhost",
    "https://models.example.test/v1",
)


@pytest.fixture(autouse=True)
def _block_network(monkeypatch: pytest.MonkeyPatch) -> None:
    def refuse(*_args: object, **_kwargs: object) -> None:
        raise AssertionError("network access is blocked in diagnostics tests")

    monkeypatch.setattr(socket.socket, "connect", refuse)
    monkeypatch.setattr(socket.socket, "connect_ex", refuse)
    monkeypatch.setattr(socket, "create_connection", refuse)


class FakeBackend:
    def __init__(self, name: str, *, fail: bool = False) -> None:
        self._name = name
        self._fail = fail

    @property
    def name(self) -> str:
        return self._name

    def generate(self, prompt: str, **_kwargs: object) -> str:
        if self._fail:
            raise RuntimeError(f"provider refused {SYNTHETIC_ASSIGNMENT}")
        return "candidate"


@pytest.fixture
def summary() -> dict:
    ensemble = LLMEnsemble(
        [FakeBackend("openai/gpt-4o"), FakeBackend("ollama/llama3.1:8b", fail=True)],
        selection_seed=7,
    )
    for _ in range(4):
        ensemble.generate("fictional prompt")
    return ensemble.provider_diagnostics_summary


def rehash(summary: dict) -> dict:
    payload = json.dumps(summary["backends"], sort_keys=True, separators=(",", ":"))
    summary["records_sha256"] = hashlib.sha256(payload.encode("utf-8")).hexdigest()
    return summary


def codes(summary: object) -> set[str]:
    return {issue.code for issue in validate_llm_provider_diagnostics_summary(summary).issues}


def messages(summary: object) -> str:
    validation = validate_llm_provider_diagnostics_summary(summary)
    return "\n".join(issue.message for issue in validation.issues)


# ---------------------------------------------------------------------------
# Valid summaries
# ---------------------------------------------------------------------------


def test_live_ensemble_summary_validates(summary: dict) -> None:
    validation = validate_llm_provider_diagnostics_summary(summary)
    assert validation.issues == ()
    assert validation.ok and validation.snapshot_ready
    assert validation.live_pricing_ready is False
    assert validation.raw_payload_replay_ready is False
    assert validation.backend_count == 2


def test_summary_from_json_file_validates(summary: dict, tmp_path: Path) -> None:
    path = tmp_path / "diagnostics.json"
    path.write_text(json.dumps(summary), encoding="utf-8")
    assert validate_llm_provider_diagnostics_summary(path).ok
    assert validate_llm_provider_diagnostics_summary(str(path)).ok


def test_validation_record_is_versioned(summary: dict) -> None:
    record = validate_llm_provider_diagnostics_summary(summary).to_record()
    assert record["schema"] == LLM_PROVIDER_DIAGNOSTICS_VALIDATION_SCHEMA
    assert record["ok"] is True and record["issues"] == []


def test_validation_does_not_mutate_input(summary: dict) -> None:
    before = copy.deepcopy(summary)
    validate_llm_provider_diagnostics_summary(summary)
    assert summary == before


def test_render_lists_backends(summary: dict) -> None:
    text = render_llm_provider_diagnostics_summary(summary)
    assert "| schema_status | ok |" in text
    assert "openai/gpt-4o" in text
    assert "ollama/llama3.1:8b" in text


# ---------------------------------------------------------------------------
# Exact-key redaction
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "key",
    [
        "api_key",
        "API-Key",
        "x-api-key",
        "authorization",
        "headers",
        "request_headers",
        "cookie",
        "raw_prompt",
        "prompt",
        "messages",
        "password",
        "client_secret",
        "openai_api_key",
        "db_password",
    ],
)
def test_forbidden_keys_are_rejected_at_any_depth(summary: dict, key: str) -> None:
    summary["backends"][0][key] = "fixture-value-should-not-appear"
    rehash(summary)
    found = codes(summary)
    assert "sensitive_forbidden_key" in found
    assert "unknown_backend_fields" in found
    assert "fixture-value-should-not-appear" not in messages(summary)


def test_forbidden_key_nested_in_counter_is_rejected(summary: dict) -> None:
    summary["call_history_retention"]["headers"] = {"x": "y"}
    assert "sensitive_forbidden_key" in codes(summary)


@pytest.mark.parametrize(
    "key",
    ["input_tokens", "total_tokens", "credential_source", "prompt_sha256", "usage_record_count"],
)
def test_ordinary_keys_are_not_forbidden(key: str) -> None:
    assert not is_forbidden_key(key)


def test_every_exact_key_is_forbidden() -> None:
    for key in FORBIDDEN_EXACT_KEYS:
        assert is_forbidden_key(key)
        assert is_forbidden_key(key.upper().replace("_", "-"))


# ---------------------------------------------------------------------------
# Pattern redaction
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("secret", SECRET_TEXTS)
def test_secret_patterns_in_values_are_rejected_without_echo(summary: dict, secret: str) -> None:
    summary["backends"][0]["backend_name"] = f"openai/{secret}"
    rehash(summary)
    assert "sensitive_secret_pattern" in codes(summary)
    assert secret not in messages(summary)
    rendered = render_llm_provider_diagnostics_summary(summary)
    assert secret not in rendered


@pytest.mark.parametrize("secret", SECRET_TEXTS)
def test_secret_patterns_in_counter_keys_are_rejected(summary: dict, secret: str) -> None:
    summary["backends"][1]["cost_status_reasons"] = {secret: 3}
    rehash(summary)
    validation = validate_llm_provider_diagnostics_summary(summary)
    found = {issue.code: issue.message for issue in validation.issues}
    assert "sensitive_secret_pattern" in found
    assert "[REDACTED_KEY]" in found["sensitive_secret_pattern"]
    assert all(secret not in message for message in found.values())


def test_redact_text_removes_all_secret_shapes() -> None:
    for secret in SECRET_TEXTS:
        assert secret not in redact_text(f"before {secret} after")


# ---------------------------------------------------------------------------
# Internal hostnames
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("host", INTERNAL_HOSTS)
def test_internal_hostnames_are_rejected(summary: dict, host: str) -> None:
    summary["backends"][0]["api_mode"] = f"route-{host}"
    rehash(summary)
    assert "sensitive_internal_hostname" in codes(summary)
    assert host not in messages(summary)
    assert host not in render_llm_provider_diagnostics_summary(summary)


@pytest.mark.parametrize(
    "label",
    ["openai/gpt-4o", "ollama/llama3.1:8b", "gemini-2.5-pro", "codex-cli/gpt-5.6-luna", "responses"],
)
def test_model_labels_are_not_hostnames(label: str) -> None:
    assert not contains_internal_host(label)
    assert find_sensitive_material({"backend_name": label}) == []


def test_redact_text_replaces_hosts() -> None:
    text = redact_text("call http://10.0.0.5:11434/api via gpu01.corp.internal")
    assert "10.0.0.5" not in text and "corp.internal" not in text
    assert text.count(REDACTED_HOST_PLACEHOLDER) == 2


# ---------------------------------------------------------------------------
# redact_sensitive_value
# ---------------------------------------------------------------------------


def test_redact_sensitive_value_scrubs_keys_values_and_hosts() -> None:
    raw = {
        "headers": {"Authorization": "Bearer abc"},
        "note": f"key {SYNTHETIC_OPENAI_KEY} at gpu01.corp.internal",
        SYNTHETIC_GITHUB_TOKEN: 1,
        "nested": [{"api_key": "x"}, float("nan"), 3],
    }
    redacted = redact_sensitive_value(raw)
    assert isinstance(redacted, dict)
    assert redacted["headers"] == REDACTED_PLACEHOLDER
    assert redacted["nested"][0] == {"api_key": REDACTED_PLACEHOLDER}
    assert redacted["nested"][1] is None
    dumped = json.dumps(redacted, allow_nan=False)
    for needle in (SYNTHETIC_OPENAI_KEY, SYNTHETIC_GITHUB_TOKEN, "corp.internal", "Bearer abc"):
        assert needle not in dumped
    # Forbidden keys stay as markers; their values and every string are clean.
    findings = find_sensitive_material(redacted)
    assert {item.code for item in findings} == {"forbidden_key"}


def test_policy_record_has_no_matched_values() -> None:
    record = sensitive_material_policy_record()
    assert record["policy"] == "exact_key_pattern_and_internal_host_scan_v1"
    assert "api_key" in record["forbidden_exact_keys"]


# ---------------------------------------------------------------------------
# Strict schema
# ---------------------------------------------------------------------------


def test_unknown_and_missing_top_level_fields(summary: dict) -> None:
    summary["raw_provider_payloads"] = True
    assert "unknown_summary_fields" in codes(summary)
    del summary["raw_provider_payloads"]
    del summary["limitations"]
    assert {"missing_summary_fields", "invalid_limitations"} <= codes(summary)


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("schema", "libreevolve.llm_provider_diagnostics.v2"),
        ("policy", "other"),
        ("status", "live"),
        ("source", "provider_api"),
    ],
)
def test_constant_fields_are_exact(summary: dict, field: str, value: str) -> None:
    summary[field] = value
    assert f"invalid_{field}" in codes(summary)


def test_pricing_overclaims_are_rejected(summary: dict) -> None:
    summary["pricing_readiness"]["live_provider_pricing"] = True
    summary["pricing_readiness"]["remaining_gap"] = []
    found = codes(summary)
    assert "live_provider_pricing_overclaim" in found
    assert "incomplete_pricing_readiness_remaining_gap" in found


def test_live_pricing_records_are_rejected(summary: dict) -> None:
    summary["backends"][0]["live_pricing_record_count"] = 1
    summary["totals"]["live_pricing_record_count"] = 1
    rehash(summary)
    assert "live_pricing_not_supported" in codes(summary)


def test_records_hash_must_match(summary: dict) -> None:
    summary["backends"][0]["calls"] += 1
    found = codes(summary)
    assert "records_sha256_mismatch" in found
    assert "call_count_mismatch" in found


def test_totals_counter_must_match_backends(summary: dict) -> None:
    summary["totals"]["provider_error_retention_modes"] = {"redacted": 99}
    assert "provider_error_retention_modes_mismatch" in codes(summary)


def test_backend_count_must_match(summary: dict) -> None:
    summary["backend_count"] = 5
    assert "backend_count_mismatch" in codes(summary)


def test_outcomes_cannot_exceed_calls(summary: dict) -> None:
    summary["backends"][0]["successes"] = summary["backends"][0]["calls"] + 1
    rehash(summary)
    assert "backend_outcome_count_mismatch" in codes(summary)


@pytest.mark.parametrize("value", [True, -1, 1.5, "3", None])
def test_counts_must_be_non_negative_integers(summary: dict, value: object) -> None:
    summary["backends"][0]["failures"] = value
    rehash(summary)
    assert "invalid_backend_failures" in codes(summary)


def test_retention_window_must_be_consistent(summary: dict) -> None:
    summary["call_history_retention"]["dropped_records"] = 3
    assert "call_history_retention_count_mismatch" in codes(summary)


def test_duplicate_backend_groups_are_rejected(summary: dict) -> None:
    summary["backends"].append(copy.deepcopy(summary["backends"][0]))
    summary["backend_count"] = 3
    rehash(summary)
    assert "duplicate_backend_group" in codes(summary)


def test_stored_chars_without_text_is_rejected(summary: dict) -> None:
    summary["backends"][0]["provider_response_stored_chars"] = 10
    summary["totals"]["provider_response_stored_chars"] += 10
    rehash(summary)
    assert "provider_response_stored_chars_without_text" in codes(summary)


def test_non_object_inputs(tmp_path: Path) -> None:
    assert codes([1, 2]) == {"invalid_shape"}
    missing = tmp_path / "missing.json"
    assert codes(missing) == {"read_error"}
    bad = tmp_path / "bad.json"
    bad.write_text("{not json", encoding="utf-8")
    assert codes(bad) == {"invalid_json"}
    nan = tmp_path / "nan.json"
    nan.write_text('{"schema": NaN}', encoding="utf-8")
    assert codes(nan) == {"invalid_json"}
    array = tmp_path / "array.json"
    array.write_text("[]", encoding="utf-8")
    assert codes(array) == {"invalid_shape"}


def test_read_error_does_not_echo_path_secret(tmp_path: Path) -> None:
    missing = tmp_path / f"{SYNTHETIC_OPENAI_KEY}.json"
    validation = validate_llm_provider_diagnostics_summary(missing)
    assert all(SYNTHETIC_OPENAI_KEY not in issue.message for issue in validation.issues)
