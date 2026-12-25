"""Offline tests for benchmark goal-prompt records (#263, part 2)."""

from __future__ import annotations

import json

import pytest

from libreevolve.problems.benchmarks.benchmark_goal_prompt import (
    GOAL_PROMPT_ISSUE_CODES,
    GOAL_PROMPT_SCHEMA,
    prompt_sha256,
    validate_goal_prompt,
)
from libreevolve.problems.benchmarks.benchmark_hardening import heldout_fingerprint
from libreevolve.problems.benchmarks.benchmark_run_contract import validate_run_contract
from tests import _benchmark_evidence_fixtures as fx

PROMPT = "Improve sort_list so that it returns the input integers in ascending order.\nKeep it pure Python."


def prompt_record(**overrides):
    text = overrides.pop("prompt", PROMPT)
    record = {
        "schema": GOAL_PROMPT_SCHEMA,
        "prompt_id": "sorting-goal-1",
        "benchmark": "sorting",
        "backend_type": "codex",
        "model": "gpt-5.6-luna",
        "prompt": text,
        "prompt_sha256": prompt_sha256(text),
        "prompt_character_count": len(text),
        "character_limit": 2000,
        "redaction_policy": "no_secrets,redact_tokens",
        "claim_boundary": "Protocol input only; not evidence of any benchmark result.",
    }
    record.update(overrides)
    return record


def contract(**overrides):
    validation = validate_run_contract(fx.contract_record(evidence_tier="live_model", **overrides))
    assert validation.ok, validation.issues
    return validation.contract


def _codes(validation) -> set[str]:
    return {item.code for item in validation.issues}


def test_valid_prompt_round_trips_with_stable_digest():
    validation = validate_goal_prompt(prompt_record(), contract=contract())
    assert validation.ok, validation.issues
    again = validate_goal_prompt(validation.prompt.to_record())
    assert again.ok and again.prompt == validation.prompt
    assert again.prompt.digest == validation.prompt.digest
    assert json.dumps(validation.to_record(), sort_keys=True) == json.dumps(again.to_record(), sort_keys=True)


def test_crlf_prompt_has_the_same_digest():
    assert prompt_sha256(PROMPT.replace("\n", "\r\n")) == prompt_sha256(PROMPT)


@pytest.mark.parametrize(
    ("overrides", "code"),
    [
        ({"schema": "libreevolve.benchmark_goal_prompt.v0"}, "invalid_schema"),
        ({"benchmark": "nope"}, "unknown_benchmark"),
        ({"prompt": "   "}, "invalid_prompt"),
        ({"character_limit": 10}, "prompt_exceeds_character_limit"),
        ({"character_limit": 0}, "invalid_character_limit"),
        ({"prompt_character_count": 3}, "prompt_character_count_mismatch"),
        ({"prompt_sha256": "0" * 64}, "prompt_digest_mismatch"),
        ({"redaction_policy": "keep_everything"}, "invalid_redaction_policy"),
        ({"claim_boundary": "This prompt proves the result."}, "claim_boundary_overclaim"),
        ({"extra": 1}, "invalid_field"),
        ({"prompt_id": "../x"}, "invalid_field"),
    ],
)
def test_invalid_prompts_are_typed(overrides, code):
    validation = validate_goal_prompt(prompt_record(**overrides))
    assert not validation.ok and code in _codes(validation)
    assert _codes(validation) <= GOAL_PROMPT_ISSUE_CODES


def test_secret_like_text_and_credential_fields_are_refused():
    fake_token = "sk-" + "A1b2C3d4" * 4
    validation = validate_goal_prompt(prompt_record(prompt=PROMPT + "\nkey " + fake_token))
    assert "secret_like_text" in _codes(validation)
    assert all(fake_token not in item.message for item in validation.issues)
    with_field = prompt_record()
    with_field["api" + "_key"] = "placeholder"
    assert "secret_like_text" in _codes(validate_goal_prompt(with_field))


def test_prompt_containing_a_heldout_case_is_refused():
    leaked = PROMPT + "\n" + json.dumps(fx.HELDOUT_CASE)
    case_contract = contract(heldout_digests=sorted([heldout_fingerprint(json.dumps(fx.HELDOUT_CASE))]))
    validation = validate_goal_prompt(prompt_record(prompt=leaked), contract=case_contract)
    assert "heldout_leak" in _codes(validation)
    assert validate_goal_prompt(prompt_record(), contract=case_contract).ok


def test_prompt_for_another_benchmark_is_refused_by_the_contract():
    validation = validate_goal_prompt(prompt_record(benchmark="sorting_network_8"), contract=contract())
    assert "benchmark_mismatch" in _codes(validation)
