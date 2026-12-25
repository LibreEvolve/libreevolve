"""Offline tests for provider profiles and run declarations (#263, part 2).

Profiles only describe an intended lane; nothing here builds a client or
makes a provider call.
"""

from __future__ import annotations

import json

import pytest

from libreevolve.problems.benchmarks.benchmark_goal_prompt import validate_goal_prompt
from libreevolve.problems.benchmarks.benchmark_hardening import heldout_fingerprint
from libreevolve.problems.benchmarks.benchmark_provider_profile import (
    PROVIDER_PROFILE_ISSUE_CODES,
    PROVIDER_PROFILE_SCHEMA,
    RUN_DECLARATION_ISSUE_CODES,
    validate_provider_profile,
    validate_run_declaration,
)
from libreevolve.problems.benchmarks.benchmark_run_contract import validate_run_contract
from tests import _benchmark_evidence_fixtures as fx
from tests.test_benchmark_goal_prompt import PROMPT, prompt_record

CODEX = {"type": "codex", "model": "gpt-5.6-luna", "reasoning_effort": "high"}


def _contract(**overrides):
    validation = validate_run_contract(fx.contract_record(evidence_tier="live_model", **overrides))
    assert validation.ok, validation.issues
    return validation.contract


def _prompt(**overrides):
    validation = validate_goal_prompt(prompt_record(**overrides))
    assert validation.ok, validation.issues
    return validation.prompt


def profile_record(contract=None, prompt=None, **overrides):
    contract = contract or _contract()
    prompt = prompt or _prompt()
    record = {
        "schema": PROVIDER_PROFILE_SCHEMA,
        "profile_id": "sorting-codex-luna-high",
        "benchmark": "sorting",
        "support_status": "supported_profile_without_certified_run_evidence",
        "backend": dict(CODEX),
        "supported_in_ci": False,
        "local_auth_required": True,
        "budget": {"max_generations": 3, "proposals_per_generation": 2, "timeout_sec": 600},
        "transcript_policy": {
            "raw_transcripts_committed": False,
            "redaction_policy": "no_secrets",
            "retention_policy": "local runs/ only",
        },
        "certification_status": "not_certified",
        "claim_ready": False,
        "run_contract_digest": contract.digest,
        "goal_prompt_digest": prompt.digest,
        "claim_boundary": "Protocol input; not benchmark evidence and does not certify any result.",
    }
    record.update(overrides)
    return record


def _codes(validation) -> set[str]:
    return {item.code for item in validation.issues}


def test_valid_profile_round_trips():
    validation = validate_provider_profile(profile_record())
    assert validation.ok, validation.issues
    again = validate_provider_profile(validation.profile.to_record())
    assert again.ok and again.profile.digest == validation.profile.digest


@pytest.mark.parametrize(
    ("overrides", "code"),
    [
        ({"backend": {"type": "codex", "model": "gpt-4o", "reasoning_effort": "high"}}, "invalid_backend"),
        ({"backend": {"type": "warp_drive", "model": "x"}}, "invalid_backend"),
        ({"supported_in_ci": True}, "codex_ci_overclaim"),
        ({"local_auth_required": False}, "codex_auth_requirement_missing"),
        ({"budget": {"max_generations": 0, "proposals_per_generation": 2, "timeout_sec": 600}}, "invalid_budget"),
        ({"budget": {"max_generations": 3, "proposals_per_generation": 2, "timeout_sec": 600, "usd": 5}},
         "invalid_budget"),
        ({"transcript_policy": {"raw_transcripts_committed": True, "redaction_policy": "no_secrets",
                                "retention_policy": "x"}}, "raw_transcript_commit_overclaim"),
        ({"certification_status": "certified"}, "certification_status_overclaim"),
        ({"claim_ready": True}, "claim_ready_overclaim"),
        ({"claim_boundary": "Benchmark evidence."}, "claim_boundary_overclaim"),
        ({"support_status": "production"}, "invalid_support_status"),
        ({"run_contract_digest": "nope"}, "invalid_digest"),
        ({"benchmark": "nope"}, "unknown_benchmark"),
    ],
)
def test_profile_overclaims_and_bad_lanes_are_typed(overrides, code):
    validation = validate_provider_profile(profile_record(**overrides))
    assert not validation.ok and code in _codes(validation)
    assert _codes(validation) <= PROVIDER_PROFILE_ISSUE_CODES


def test_literal_credentials_are_refused_without_echoing_them():
    fake_token = "sk-" + "Z9y8X7w6" * 4
    record = profile_record(backend=dict(CODEX, api_key_env="OPENAI_API_KEY"))
    assert "invalid_backend" in _codes(validate_provider_profile(record))
    record = profile_record()
    record["transcript_policy"] = dict(record["transcript_policy"], retention_policy=fake_token)
    validation = validate_provider_profile(record)
    assert "secret_like_text" in _codes(validation)
    assert fake_token not in json.dumps(validation.to_record())


def test_run_declaration_binds_contract_profile_and_prompt():
    contract, prompt = _contract(), _prompt()
    profile = validate_provider_profile(profile_record(contract, prompt)).profile
    declaration = validate_run_declaration(contract, profile, prompt)
    assert declaration.ok, declaration.issues
    record = declaration.to_record()
    assert record["boundary"] == "declaration_of_intent_not_run_evidence"
    assert json.dumps(record, sort_keys=True) == json.dumps(
        validate_run_declaration(contract, profile, prompt).to_record(), sort_keys=True
    )


def test_run_declaration_mismatches():
    contract, prompt = _contract(), _prompt()
    profile = validate_provider_profile(profile_record(contract, prompt)).profile
    other_prompt = _prompt(model="gpt-5.6-other", prompt=PROMPT + " Be brief.")
    synthetic = validate_run_contract(fx.contract_record()).contract
    codes = {item.code for item in validate_run_declaration(synthetic, profile, other_prompt).issues}
    assert {
        "contract_digest_mismatch",
        "goal_prompt_digest_mismatch",
        "model_mismatch",
        "evidence_tier_mismatch",
    } <= codes
    assert codes <= RUN_DECLARATION_ISSUE_CODES


def test_run_declaration_refuses_a_leaky_prompt():
    leaky = _prompt(prompt=PROMPT + "\nsecret case")
    contract = _contract(heldout_digests=sorted([heldout_fingerprint("secret case")]))
    profile = validate_provider_profile(profile_record(contract, leaky)).profile
    codes = {item.code for item in validate_run_declaration(contract, profile, leaky).issues}
    assert codes == {"heldout_leak"}
