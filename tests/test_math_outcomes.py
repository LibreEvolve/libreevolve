"""Offline tests for typed math outcome records (#263)."""

from __future__ import annotations

from dataclasses import replace
import json

import pytest

from libreevolve.problems.benchmarks._outcome_proof import OutcomePromotionError
from libreevolve.problems.benchmarks.math_outcomes import (
    MATH_OUTCOME_ISSUE_CODES,
    build_math_outcome,
    compare_to_prior,
    is_live_verified,
    summarize_math_outcomes,
    summary_json,
    validate_math_outcome,
    verify_math_outcome,
)
from libreevolve.problems.benchmarks.result_certification import certify_result
from tests import _benchmark_evidence_fixtures as fx


def _rank_outcome(tier: str = "fixture", value: object = 7, **kwargs):
    return build_math_outcome(
        instance_id="mm-2x2x2",
        problem_family="matrix_multiplication",
        evidence_tier=tier,
        direction="minimize",
        precision=0,
        value=value,
        prior_best=7,
        prior_best_reference="Strassen 1969",
        **kwargs,
    )


def _codes(issues) -> set[str]:
    return {item.code for item in issues}


def test_comparisons_use_quantized_decimals():
    assert compare_to_prior("0.30", "0.30", "maximize", 2) == "matched"
    assert compare_to_prior("0.31", "0.30", "maximize", 2) == "improved"
    assert compare_to_prior("0.31", "0.30", "minimize", 2) == "worse"
    assert compare_to_prior("5", None, "minimize", 0) == "not_compared"
    outcome = build_math_outcome(
        instance_id="sum-noise", problem_family="fictional", evidence_tier="synthetic",
        direction="maximize", precision=6, value=0.1 + 0.2, prior_best=0.3,
    )
    assert outcome.value == "0.300000" and outcome.comparison == "matched"
    with pytest.raises(ValueError):
        compare_to_prior("0.3", "0.30", "maximize", 2)


def test_fixture_outcome_is_verified_by_a_bound_certification(tmp_path):
    claim = fx.strassen_claim(tmp_path)
    certification = certify_result(claim, tmp_path)
    verified = verify_math_outcome(_rank_outcome(), certification, claim)
    assert verified.status == "verified"
    assert verified.certification_digest == certification.digest
    assert verified.evidence_tier == "fixture" and not verified.live_verified_shape
    parsed, issues = validate_math_outcome(verified.to_record())
    assert not issues and parsed == verified


def test_promotion_refusals_are_typed(tmp_path):
    claim = fx.strassen_claim(tmp_path)
    certification = certify_result(claim, tmp_path)
    cases = [
        (_rank_outcome(), certify_result({}, tmp_path), claim, "certification_not_passed"),
        (_rank_outcome(), certification, dict(claim, claim_id="other"), "certification_claim_mismatch"),
        (_rank_outcome(tier="synthetic"), certification, claim, "certification_tier_mismatch"),
        (_rank_outcome(value=6), certification, claim, "certification_value_mismatch"),
    ]
    for outcome, cert, bound_claim, reason in cases:
        with pytest.raises(OutcomePromotionError) as info:
            verify_math_outcome(outcome, cert, bound_claim)
        assert info.value.reason == reason
    verified = verify_math_outcome(_rank_outcome(), certification, claim)
    with pytest.raises(OutcomePromotionError) as info:
        verify_math_outcome(verified, certification, claim)
    assert info.value.reason == "already_verified"


def _live_setup(tmp_path):
    provenance = fx.write_fictional_live_run(tmp_path)
    claim = fx.strassen_claim(tmp_path, evidence_tier="live_model")
    return provenance, claim, certify_result(claim, tmp_path)


def test_live_outcome_needs_rehashed_provenance(tmp_path):
    provenance, claim, certification = _live_setup(tmp_path)
    bare = _rank_outcome(tier="live_model")
    with pytest.raises(OutcomePromotionError) as info:
        verify_math_outcome(bare, certification, claim, live_root=tmp_path)
    assert info.value.reason == "live_provenance_missing"
    outcome = _rank_outcome(tier="live_model", live_provenance=provenance)
    with pytest.raises(OutcomePromotionError) as info:
        verify_math_outcome(outcome, certification, claim)
    assert info.value.reason == "live_provenance_missing"
    verified = verify_math_outcome(outcome, certification, claim, live_root=tmp_path)
    assert verified.live_verified_shape
    assert is_live_verified(verified, certification, claim, live_root=tmp_path)


def test_tampered_live_artifacts_block_promotion(tmp_path):
    provenance, claim, certification = _live_setup(tmp_path)
    outcome = _rank_outcome(tier="live_model", live_provenance=provenance)
    verified = verify_math_outcome(outcome, certification, claim, live_root=tmp_path)
    calls = tmp_path / "live" / "llm_calls.jsonl"
    calls.write_text(calls.read_text(encoding="utf-8") + "{}\n", encoding="utf-8")
    with pytest.raises(OutcomePromotionError) as info:
        verify_math_outcome(outcome, certification, claim, live_root=tmp_path)
    assert info.value.reason == "live_artifact_digest_mismatch"
    assert not is_live_verified(verified, certification, claim, live_root=tmp_path)


def test_declared_call_count_must_match_the_log(tmp_path):
    provenance, claim, certification = _live_setup(tmp_path)
    inflated = dict(provenance, llm_call_count=5)
    outcome = _rank_outcome(tier="live_model", live_provenance=inflated)
    with pytest.raises(OutcomePromotionError) as info:
        verify_math_outcome(outcome, certification, claim, live_root=tmp_path)
    assert info.value.reason == "live_call_log_invalid"


def test_relabelled_record_is_not_live_verified(tmp_path):
    provenance, claim, certification = _live_setup(tmp_path)
    fixture_claim = fx.strassen_claim(tmp_path)
    fixture_cert = certify_result(fixture_claim, tmp_path)
    fixture_verified = verify_math_outcome(_rank_outcome(), fixture_cert, fixture_claim)
    forged = replace(
        fixture_verified, evidence_tier="live_model",
        live_provenance=_rank_outcome(tier="live_model", live_provenance=provenance).live_provenance,
    )
    assert forged.live_verified_shape
    assert not is_live_verified(forged, fixture_cert, fixture_claim, live_root=tmp_path)
    assert not is_live_verified(forged, certification, claim, live_root=tmp_path)


def test_fixture_and_synthetic_outcomes_cannot_carry_live_provenance(tmp_path):
    provenance = fx.write_fictional_live_run(tmp_path)
    with pytest.raises(ValueError):
        _rank_outcome(tier="fixture", live_provenance=provenance)
    record = _rank_outcome().to_record()
    record["live_provenance"] = provenance
    _, issues = validate_math_outcome(record)
    assert "live_provenance_not_allowed" in _codes(issues)


@pytest.mark.parametrize(
    ("change", "code"),
    [
        ({"status": "verified"}, "verified_without_certification"),
        ({"certification_digest": "a" * 64}, "claimed_with_certification"),
        ({"evidence_tier": "live_model", "status": "verified", "certification_digest": "a" * 64},
         "live_verified_without_provenance"),
        ({"value": "7.0"}, "value_not_quantized"),
        ({"comparison": "improved"}, "comparison_mismatch"),
        ({"direction": "up"}, "unknown_direction"),
        ({"evidence_tier": "paper"}, "unknown_evidence_tier"),
        ({"schema": "libreevolve.math_outcome.v0"}, "invalid_schema"),
    ],
)
def test_validation_rejects_inconsistent_records(change, code):
    record = _rank_outcome().to_record()
    record.update(change)
    outcome, issues = validate_math_outcome(record)
    assert outcome is None and code in _codes(issues)
    assert _codes(issues) <= MATH_OUTCOME_ISSUE_CODES


def test_summary_keeps_tiers_apart_and_is_byte_identical():
    outcomes = [
        _rank_outcome(),
        _rank_outcome(value=6),
        _rank_outcome(tier="synthetic", value=8),
        build_math_outcome(
            instance_id="free", problem_family="fictional", evidence_tier="synthetic",
            direction="maximize", precision=3, value=1.5,
        ),
    ]
    summary = summarize_math_outcomes(outcomes)
    assert summary["tiers"]["fixture"]["total"] == 2
    assert summary["tiers"]["fixture"]["improved"] == 1
    assert summary["tiers"]["fixture"]["percent"]["improved"] == "50.00"
    assert summary["tiers"]["synthetic"]["worse"] == 1
    assert summary["tiers"]["synthetic"]["not_compared"] == 1
    assert summary["tiers"]["live_model"]["total"] == 0
    text = summary_json(summary)
    assert text == summary_json(summarize_math_outcomes(list(reversed(outcomes))))
    assert json.loads(text)["percent_rounding"] == "half_even"
