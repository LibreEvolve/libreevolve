"""Offline tests for provider-aware prompt token counter discovery."""

from __future__ import annotations

import pytest

from libreevolve.llm.backend_registry import BACKEND_TYPES
from libreevolve.llm.tokenization import (
    PROMPT_TOKEN_COUNTER_CAPABILITY_SCHEMA,
    PROVIDER_TOKEN_COUNTER_UNAVAILABLE_REASONS,
    discover_prompt_token_counter,
    provider_token_counter_unavailable_reason,
)


def test_every_backend_type_has_an_explicit_reason():
    assert set(PROVIDER_TOKEN_COUNTER_UNAVAILABLE_REASONS) == set(BACKEND_TYPES)


@pytest.mark.parametrize(
    ("backend_type", "reason"),
    [
        ("codex", "no_local_tokenizer_registered"),
        ("anthropic", "provider_counter_requires_remote_call"),
        ("gemini", "provider_counter_requires_remote_call"),
        ("openai", "local_tokenizer_not_enabled_may_download_encodings"),
        ("ollama", "server_side_tokenizer_not_exposed_locally"),
        ("custom", "custom_backend_counter_not_supported"),
        ("mystery", "no_local_tokenizer_registered"),
        (None, "no_local_tokenizer_registered"),
    ],
)
def test_reason_per_backend_type(backend_type, reason):
    assert provider_token_counter_unavailable_reason(backend_type) == reason


def test_mixed_provider_discovery_is_unavailable_and_records_each_backend():
    specs = [
        {"type": "anthropic", "model": "claude-fake", "role": "mutation"},
        {"type": "openai", "model": "gpt-4.1", "role": "mutation"},
        {"type": "ollama", "model": "llama3.1", "role": "mutation"},
        {"type": "gemini", "model": "gemini-2.5-flash", "role": "analysis"},
    ]
    counter, record = discover_prompt_token_counter(specs, role="mutation")
    assert counter is None
    assert record["schema"] == PROMPT_TOKEN_COUNTER_CAPABILITY_SCHEMA
    assert record["status"] == "unavailable"
    assert record["eligible_backend_indices"] == [0, 1, 2]
    assert [item["type"] for item in record["backends"]] == ["anthropic", "openai", "ollama"]
    assert [item["reason"] for item in record["backends"]] == [
        "provider_counter_requires_remote_call",
        "local_tokenizer_not_enabled_may_download_encodings",
        "server_side_tokenizer_not_exposed_locally",
    ]


def test_role_scoped_indices_select_the_gemini_backend():
    specs = [
        {"type": "openai", "model": "gpt-4.1"},
        {"type": "gemini", "model": "gemini-2.5-flash"},
    ]
    counter, record = discover_prompt_token_counter(
        specs, role="analysis", role_backend_indices={"analysis": [1]}
    )
    assert counter is None
    assert record["selection_scope"] == "role_scoped_backends"
    assert record["backends"] == [
        {
            "backend_idx": 1,
            "type": "gemini",
            "model": "gemini-2.5-flash",
            "status": "unavailable",
            "source": None,
            "counter_name": None,
            "reason": "provider_counter_requires_remote_call",
        }
    ]


def test_discovery_never_imports_a_tokenizer(monkeypatch):
    imported = []
    monkeypatch.setattr("importlib.import_module", lambda name, *a: imported.append(name))
    discover_prompt_token_counter([{"type": "openai", "model": "gpt-4.1"}])
    assert imported == []
