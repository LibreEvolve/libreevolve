"""Offline tests for static provider capability lookup records.

Capability fields must agree with the backend registry (#235) rather than a
second table, and endpoints or credentials must never reach a record.
Sockets are blocked for the whole module.
"""

from __future__ import annotations

import copy
import hashlib
import json
import socket
from pathlib import Path

import pytest

from libreevolve.llm.backend_registry import BACKEND_TYPES, builtin_backend_registry
from libreevolve.llm.capability_policy import (
    CORE_LOCAL_VALIDATION,
    CUSTOM_BACKEND_CREDENTIAL_SOURCE,
    OPENAI_LOCAL_VALIDATION,
    PROVIDER_CAPABILITY_LOOKUP_POLICY_SCHEMA,
    PROVIDER_CAPABILITY_RECORD_SCHEMA,
    ProviderCapabilityPolicyError,
    build_provider_capability_lookup_policy,
    expected_provider_capabilities,
    validate_provider_capability_lookup_policy,
)
from libreevolve.llm.client_context import PROVIDER_CLIENT_CONTEXT_FIELDS
from libreevolve.llm.request_params import provider_request_parameter_fields
from libreevolve.llm.tokenization import provider_token_counter_unavailable_reason

SYNTHETIC_OPENAI_KEY = "sk-proj-FAKEcapabilityFIXTURE0123456789"  # pragma: allowlist secret
SYNTHETIC_ANTHROPIC_KEY = "sk-ant-FAKEcapabilityFIXTURE0123456789"  # pragma: allowlist secret
INTERNAL_BASE_URL = "https://llm-gateway.corp.internal/v1"
INTERNAL_OLLAMA_HOST = "http://10.20.30.40:11434"

SPECS = [
    {"type": "codex", "model": "gpt-5.6-luna"},
    {
        "type": "openai",
        "model": "gpt-4o",
        "base_url": INTERNAL_BASE_URL,
        "organization": "org-fixture",
        "temperature": 0.2,
        "seed": 3,
    },
    {"type": "anthropic", "model": "claude-fixture", "top_p": 0.9},
    {"type": "gemini", "model": "gemini-2.5-pro", "api_version": "v1beta"},
    {"type": "ollama", "model": "llama3.1:8b", "host": INTERNAL_OLLAMA_HOST},
    {"type": "custom", "import_path": "fixture_pkg.backends:FixtureBackend", "kwargs": {"depth": 2}},
]


@pytest.fixture(autouse=True)
def _block_network(monkeypatch: pytest.MonkeyPatch) -> None:
    def refuse(*_args: object, **_kwargs: object) -> None:
        raise AssertionError("network access is blocked in capability tests")

    monkeypatch.setattr(socket.socket, "connect", refuse)
    monkeypatch.setattr(socket.socket, "connect_ex", refuse)
    monkeypatch.setattr(socket, "create_connection", refuse)


@pytest.fixture
def policy() -> dict:
    return build_provider_capability_lookup_policy(copy.deepcopy(SPECS))


def rehash(policy: dict) -> dict:
    payload = json.dumps(policy["records"], sort_keys=True, separators=(",", ":"))
    policy["records_sha256"] = hashlib.sha256(payload.encode("utf-8")).hexdigest()
    return policy


def codes(policy: object) -> set[str]:
    return {issue.code for issue in validate_provider_capability_lookup_policy(policy).issues}


# ---------------------------------------------------------------------------
# Building from the registry
# ---------------------------------------------------------------------------


def test_policy_for_all_providers_validates(policy: dict) -> None:
    validation = validate_provider_capability_lookup_policy(policy)
    assert validation.issues == ()
    assert validation.ok and validation.static_lookup_ready
    assert validation.live_lookup_ready is False
    assert validation.record_count == len(SPECS)
    assert policy["schema"] == PROVIDER_CAPABILITY_LOOKUP_POLICY_SCHEMA
    assert [record["provider"] for record in policy["records"]] == [s["type"] for s in SPECS]


@pytest.mark.parametrize("provider", [t for t in BACKEND_TYPES if t != "custom"])
def test_builtin_records_agree_with_registry(policy: dict, provider: str) -> None:
    record = next(r for r in policy["records"] if r["provider"] == provider)
    entry = builtin_backend_registry()[provider]
    assert record["schema"] == PROVIDER_CAPABILITY_RECORD_SCHEMA
    assert record["credential_source"] == entry["credential_source"]
    assert record["optional_dependency"] == entry["optional_dependency"]
    assert record["request_parameter_fields"] == entry["request_parameter_fields"]
    assert record["request_parameter_fields"] == sorted(provider_request_parameter_fields(provider))
    assert record["client_context_fields"] == entry["client_context_fields"]
    assert record["client_context_fields"] == sorted(PROVIDER_CLIENT_CONTEXT_FIELDS[provider])
    assert record["prompt_token_counter_reason"] == provider_token_counter_unavailable_reason(provider)
    assert set(CORE_LOCAL_VALIDATION) <= set(record["local_validation"])
    for field in (
        "live_model_registry_lookup",
        "provider_service_api_version_lookup",
        "provider_account_availability_check",
    ):
        assert record[field] is False
    assert record["offline_compatible"] is True


def test_openai_record_has_api_mode_checks(policy: dict) -> None:
    record = policy["records"][1]
    assert set(OPENAI_LOCAL_VALIDATION) <= set(record["local_validation"])
    assert record["api_mode_policy_ref"] is not None
    assert record["request_parameters_configured"] == ["seed", "temperature"]
    assert record["client_context_configured"] == ["base_url", "organization"]


def test_custom_record_records_no_credential_or_model(policy: dict) -> None:
    record = policy["records"][-1]
    assert record["model"] is None
    assert record["credential_source"] == CUSTOM_BACKEND_CREDENTIAL_SOURCE
    assert record["request_parameter_fields"] == []
    assert record["prompt_token_counter_reason"] == provider_token_counter_unavailable_reason("custom")


def test_endpoints_and_import_kwargs_never_reach_the_policy(policy: dict) -> None:
    dumped = json.dumps(policy)
    for needle in (INTERNAL_BASE_URL, "corp.internal", INTERNAL_OLLAMA_HOST, "10.20.30.40", "org-fixture", "fixture_pkg"):
        assert needle not in dumped
    assert policy["records"][4]["client_context_configured"] == ["host"]


def test_policy_is_deterministic() -> None:
    first = build_provider_capability_lookup_policy(copy.deepcopy(SPECS))
    second = build_provider_capability_lookup_policy(copy.deepcopy(SPECS))
    assert first == second


def test_expected_capabilities_reject_unknown_provider() -> None:
    with pytest.raises(ProviderCapabilityPolicyError):
        expected_provider_capabilities("mystery")


@pytest.mark.parametrize(
    "specs",
    [
        [],
        [{"type": "mystery", "model": "x"}],
        [{"type": "codex", "model": "gpt-5.6-luna", "temperature": 0.5}],
        [{"type": "anthropic", "model": "claude-fixture", "temperature": 1.5}],
    ],
)
def test_build_rejects_specs_the_runtime_rejects(specs: list) -> None:
    with pytest.raises(ProviderCapabilityPolicyError):
        build_provider_capability_lookup_policy(specs)


@pytest.mark.parametrize("secret", [SYNTHETIC_OPENAI_KEY, SYNTHETIC_ANTHROPIC_KEY])
def test_build_errors_are_redacted(secret: str) -> None:
    with pytest.raises(ProviderCapabilityPolicyError) as excinfo:
        build_provider_capability_lookup_policy([{"type": "openai", "model": secret}])
    assert secret not in str(excinfo.value)


def test_policy_round_trips_through_json_file(policy: dict, tmp_path: Path) -> None:
    path = tmp_path / "capabilities.json"
    path.write_text(json.dumps(policy), encoding="utf-8")
    assert validate_provider_capability_lookup_policy(path).ok


# ---------------------------------------------------------------------------
# Strict validation
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("field", "value", "code"),
    [
        ("credential_source", "api_key_inline", "registry_mismatch_credential_source"),
        ("request_parameter_fields", ["temperature"], "registry_mismatch_request_parameter_fields"),
        ("client_context_fields", [], "registry_mismatch_client_context_fields"),
        ("prompt_token_counter_reason", "exact_local", "registry_mismatch_prompt_token_counter_reason"),
        ("optional_dependency", "none", "registry_mismatch_optional_dependency"),
        ("live_model_registry_lookup", True, "live_model_registry_lookup_overclaim"),
        ("offline_compatible", False, "invalid_offline_compatible"),
        ("schema", "libreevolve.provider_capability_record.v2", "invalid_record_schema"),
    ],
)
def test_record_tampering_is_rejected(policy: dict, field: str, value: object, code: str) -> None:
    policy["records"][1][field] = value
    rehash(policy)
    assert code in codes(policy)


def test_configured_fields_must_be_supported(policy: dict) -> None:
    policy["records"][0]["request_parameters_configured"] = ["temperature"]
    policy["records"][3]["client_context_configured"] = ["base_url"]
    rehash(policy)
    found = codes(policy)
    assert "unsupported_request_parameters_configured" in found
    assert "unsupported_client_context_configured" in found


def test_local_validation_vocabulary_is_closed(policy: dict) -> None:
    policy["records"][1]["local_validation"] = list(CORE_LOCAL_VALIDATION) + ["trust_me"]
    rehash(policy)
    found = codes(policy)
    assert "unknown_local_validation" in found
    assert "missing_required_local_validation" in found


def test_readiness_overclaim_is_rejected(policy: dict) -> None:
    policy["capability_readiness"]["provider_account_availability_validation"] = True
    assert "provider_account_availability_validation_overclaim" in codes(policy)


@pytest.mark.parametrize(
    ("field", "value"),
    [("live_lookup", "supported"), ("provider_model_registry", "queried"), ("network_calls_before_run", "allowed")],
)
def test_policy_constants_are_exact(policy: dict, field: str, value: str) -> None:
    policy[field] = value
    assert f"invalid_{field}" in codes(policy)


def test_unknown_and_missing_fields(policy: dict) -> None:
    policy["extra"] = 1
    del policy["records"][0]["model"]
    rehash(policy)
    found = codes(policy)
    assert {"unknown_policy_fields", "missing_record_fields", "invalid_model"} <= found


def test_counts_indices_and_hash(policy: dict) -> None:
    policy["record_count"] = 2
    policy["records"][2]["backend_index"] = 9
    found = codes(policy)
    assert {"record_count_mismatch", "invalid_backend_index", "records_sha256_mismatch"} <= found


def test_builtin_record_requires_model(policy: dict) -> None:
    policy["records"][0]["model"] = None
    rehash(policy)
    assert "invalid_model" in codes(policy)


# ---------------------------------------------------------------------------
# Secret redaction
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("key", ["api_key", "Authorization", "headers", "x-api-key", "openai_api_key"])
def test_forbidden_keys_are_rejected(policy: dict, key: str) -> None:
    policy["records"][1][key] = "fixture-credential-value"
    rehash(policy)
    validation = validate_provider_capability_lookup_policy(policy)
    found = {issue.code for issue in validation.issues}
    assert "sensitive_forbidden_key" in found
    assert all("fixture-credential-value" not in issue.message for issue in validation.issues)


@pytest.mark.parametrize("secret", [SYNTHETIC_OPENAI_KEY, SYNTHETIC_ANTHROPIC_KEY])
def test_secret_shaped_model_is_rejected_without_echo(policy: dict, secret: str) -> None:
    policy["records"][1]["model"] = secret
    rehash(policy)
    validation = validate_provider_capability_lookup_policy(policy)
    found = {issue.code for issue in validation.issues}
    assert {"sensitive_secret_pattern", "invalid_model"} <= found
    assert all(secret not in issue.message for issue in validation.issues)


@pytest.mark.parametrize("value", [INTERNAL_BASE_URL, "gpu01.corp.internal", "192.168.1.20"])
def test_internal_hosts_are_rejected(policy: dict, value: str) -> None:
    policy["records"][4]["client_context_configured"] = [value]
    rehash(policy)
    assert "sensitive_internal_hostname" in codes(policy)


def test_invalid_inputs(tmp_path: Path) -> None:
    assert codes("not-a-file.json") == {"read_error"}
    bad = tmp_path / "bad.json"
    bad.write_text("{", encoding="utf-8")
    assert codes(bad) == {"invalid_json"}
    assert codes(42) == {"invalid_shape"}
