"""Offline tests for typed benchmark run contracts (#263)."""

from __future__ import annotations

import pytest

from libreevolve.core.reference_verifier import ReferenceVerificationResult
from libreevolve.problems.benchmarks._evidence import parse_quantized, quantize
from libreevolve.problems.benchmarks.benchmark_run_contract import (
    RUN_CONTRACT_ISSUE_CODES,
    validate_run_contract,
    validate_run_record,
    seed_result_from_verification,
)
from tests import _benchmark_evidence_fixtures as fx


@pytest.fixture(scope="module")
def verification():
    return fx.sorting_verification()


@pytest.fixture
def run(tmp_path, verification):
    return fx.build_sorting_run(tmp_path, verification[1])


def _codes(issues) -> set[str]:
    return {item.code for item in issues}


def test_quantize_is_platform_stable_and_never_hashes_raw_floats():
    assert quantize(0.1 + 0.2, 6) == quantize(0.3, 6) == "0.300000"
    assert quantize(-0.0, 2) == "0.00"
    assert quantize(2.5, 0) == "2" and quantize(3.5, 0) == "4"  # half-even
    assert parse_quantized("0.300000", 6) is not None
    assert parse_quantized("0.3", 6) is None
    for bad in (float("nan"), float("inf"), True, None, "abc"):
        with pytest.raises(ValueError):
            quantize(bad, 3)
    with pytest.raises(ValueError):
        quantize(1.0, 13)


def test_valid_contract_round_trips_with_stable_digest(run):
    again = validate_run_contract(run.contract.to_record())
    assert again.ok and again.contract == run.contract
    assert again.contract.digest == run.contract.digest
    assert len(run.contract.digest) == 64


@pytest.mark.parametrize(
    ("overrides", "code"),
    [
        ({"benchmark": "not_a_benchmark"}, "unknown_benchmark"),
        ({"evidence_tier": "live"}, "unknown_evidence_tier"),
        ({"seeds": [2, 1, 0]}, "invalid_seeds"),
        ({"seeds": [0, 0, 1]}, "invalid_seeds"),
        ({"seeds": [0, True]}, "invalid_seeds"),
        ({"seeds": [0, 1]}, "insufficient_seeds"),
        ({"score_precision": 13}, "invalid_precision"),
        ({"verifier_pin_digest": "sha256:abc"}, "invalid_digest"),
        ({"expected_artifacts": ["../escape.json"]}, "unsafe_path"),
        ({"expected_artifacts": ["C:/abs.json"]}, "unsafe_path"),
        ({"input_pins": {"/etc/passwd": "0" * 64}}, "unsafe_path"),
        ({"heldout_digests": ["nothex"]}, "invalid_digest"),
        ({"schema": "libreevolve.benchmark_run_contract.v0"}, "invalid_schema"),
        ({"surprise": 1}, "invalid_field"),
    ],
)
def test_contract_rejections_are_typed(overrides, code):
    validation = validate_run_contract(fx.contract_record(**overrides))
    assert not validation.ok and validation.contract is None
    assert code in _codes(validation.issues)
    assert _codes(validation.issues) <= RUN_CONTRACT_ISSUE_CODES


def test_run_record_satisfies_contract_and_rehashes_artifacts(run):
    result = validate_run_record(run.contract, run.run_record, artifact_root=run.artifact_root)
    assert result.ok, result.issues


def test_seed_coverage_is_exact(run):
    record = dict(run.run_record)
    results = list(record["seed_results"])
    missing = dict(record, seed_results=results[:2])
    assert "seed_missing" in _codes(validate_run_record(run.contract, missing).issues)
    extra = dict(record, seed_results=results + [dict(results[0], seed=99)])
    assert "seed_unexpected" in _codes(validate_run_record(run.contract, extra).issues)
    duplicate = dict(record, seed_results=results + [results[0]])
    assert "seed_duplicate" in _codes(validate_run_record(run.contract, duplicate).issues)


def test_unquantized_score_is_rejected(run):
    record = dict(run.run_record)
    record["seed_results"] = [dict(item, score="1.0") for item in record["seed_results"]]
    assert "score_not_quantized" in _codes(validate_run_record(run.contract, record).issues)


def test_edited_contract_no_longer_matches_the_run(run):
    edited = validate_run_contract(fx.contract_record(
        verifier_pin_digest=run.contract.verifier_pin_digest,
        input_pins=dict(run.contract.input_pins),
        seeds=[0, 1, 2, 3],
    )).contract
    assert edited is not None
    codes = _codes(validate_run_record(edited, run.run_record).issues)
    assert {"contract_digest_mismatch", "seed_missing"} <= codes


def test_tampered_or_undeclared_artifacts_are_caught(run):
    (run.artifact_root / "results.json").write_text("[]\n", encoding="utf-8")
    codes = _codes(validate_run_record(run.contract, run.run_record, artifact_root=run.artifact_root).issues)
    assert codes == {"artifact_digest_mismatch"}
    record = dict(run.run_record, artifacts=dict(run.run_record["artifacts"], **{"extra.txt": "0" * 64}))
    codes = _codes(validate_run_record(run.contract, record, artifact_root=run.artifact_root).issues)
    assert {"artifact_unexpected", "artifact_file_missing"} <= codes


def test_tier_and_benchmark_mismatch(run):
    record = dict(run.run_record, evidence_tier="live_model", benchmark="sorting_network_8")
    codes = _codes(validate_run_record(run.contract, record).issues)
    assert {"evidence_tier_mismatch", "benchmark_mismatch"} <= codes


def test_seed_result_needs_an_execution_bound_verification(verification):
    _, result = verification
    seed = seed_result_from_verification(0, result, precision=4, accepted=True)
    assert seed.score == quantize(result.score, 4)
    assert seed.receipt_digest == result.receipt_digest
    rejected = ReferenceVerificationResult(status="rejected", reason="candidate_failed")
    with pytest.raises(ValueError):
        seed_result_from_verification(0, rejected, precision=4, accepted=False)
    with pytest.raises(ValueError):
        seed_result_from_verification(-1, result, precision=4, accepted=True)
