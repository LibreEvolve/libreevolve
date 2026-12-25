"""Offline tests for independent result re-certification (#263)."""

from __future__ import annotations

import json

import pytest

from libreevolve.problems.benchmarks._evidence import quantize
from libreevolve.problems.benchmarks.result_certification import (
    CertificationReason,
    ResultCertification,
    certify_result,
)
from tests import _benchmark_evidence_fixtures as fx


@pytest.fixture(scope="module")
def sorting_score() -> str:
    _, result = fx.sorting_verification()
    assert result.passed and result.score is not None
    return quantize(result.score, fx.PRECISION)


def _reason(certification: ResultCertification) -> str | None:
    return None if certification.reason is None else certification.reason.value


def test_strassen_claim_is_recertified_from_artifacts(tmp_path):
    claim = fx.strassen_claim(tmp_path)
    certification = certify_result(claim, tmp_path)
    assert certification.certified, certification.detail
    record = certification.to_record()
    assert record["stored_certificate_trusted"] is False
    assert record["authority"] == "fresh_local_recheck"
    assert record["fresh"]["claimed_rank"] == 7 and record["fresh"]["certified"] is True
    assert record["evidence_tier"] == "fixture"


def test_claim_without_stored_certificate_is_still_certified(tmp_path):
    assert certify_result(fx.strassen_claim(tmp_path, with_certificate=False), tmp_path).certified


def test_certification_json_is_byte_identical(tmp_path):
    claim = fx.strassen_claim(tmp_path)
    first = certify_result(claim, tmp_path).to_json()
    assert first == certify_result(json.loads(json.dumps(claim)), tmp_path).to_json()


def test_artifact_edited_after_claim_is_rejected_before_checking(tmp_path):
    claim = fx.strassen_claim(tmp_path)
    path = tmp_path / "strassen" / "algorithm.json"
    path.write_text(path.read_text(encoding="utf-8") + " ", encoding="utf-8")
    assert _reason(certify_result(claim, tmp_path)) == "artifact_digest_mismatch"


def test_stored_certificate_is_never_trusted(tmp_path):
    claim = fx.strassen_claim(tmp_path)
    cert_path = tmp_path / "strassen" / "certificate.json"
    cert = json.loads(cert_path.read_text(encoding="utf-8"))
    cert["effective_rank"] = 6
    fx.write_json(cert_path, cert)
    assert _reason(certify_result(fx.rehash_claim(claim, tmp_path), tmp_path)) == "certificate_mismatch"


def test_broken_decomposition_fails_the_fresh_check(tmp_path):
    claim = fx.strassen_claim(tmp_path, with_certificate=False)
    path = tmp_path / "strassen" / "algorithm.json"
    record = json.loads(path.read_text(encoding="utf-8"))
    record["u"][0][0] = 2
    fx.write_json(path, record)
    certification = certify_result(fx.rehash_claim(claim, tmp_path), tmp_path)
    assert _reason(certification) == "fresh_check_failed"
    assert certification.fresh["reason"] == "reconstruction_mismatch"


def test_claim_must_match_the_certified_values(tmp_path):
    # A lower claimed rank trips the certifier's bound; a different shape the shape pin.
    assert _reason(certify_result(fx.strassen_claim(tmp_path, claimed_rank=6), tmp_path)) == "fresh_check_failed"
    wider = fx.strassen_claim(tmp_path, with_certificate=False, claimed_rank=8)
    assert _reason(certify_result(wider, tmp_path)) == "claimed_value_mismatch"


@pytest.mark.parametrize(
    ("change", "reason"),
    [
        ({"schema": "libreevolve.result_claim.v0"}, "claim_malformed"),
        ({"claim_id": "../bad"}, "claim_malformed"),
        ({"evidence_tier": "verified"}, "claim_malformed"),
        ({"kind": "paper_claim"}, "unsupported_kind"),
        ({"artifacts": {"../algorithm.json": "0" * 64}}, "artifact_unsafe_path"),
        ({"artifacts": {"strassen/missing.json": "0" * 64}}, "artifact_missing"),
        ({"decomposition_path": "strassen/other.json"}, "artifact_undeclared"),
        ({"expected_shape": [2, 2]}, "claim_malformed"),
    ],
)
def test_malformed_claims_have_typed_reasons(tmp_path, change, reason):
    claim = fx.strassen_claim(tmp_path)
    claim.update(change)
    certification = certify_result(claim, tmp_path)
    assert not certification.certified and _reason(certification) == reason
    assert certification.reason in set(CertificationReason)


def test_non_mapping_and_non_finite_claims_never_raise(tmp_path):
    assert _reason(certify_result([], tmp_path)) == "claim_malformed"
    claim = fx.strassen_claim(tmp_path, claimed_rank=float("nan"))
    assert _reason(certify_result(claim, tmp_path)) == "claim_malformed"


def test_benchmark_candidate_is_rescored_by_a_fresh_verifier(tmp_path, sorting_score):
    claim = fx.sorting_candidate_claim(tmp_path, sorting_score)
    certification = certify_result(claim, tmp_path)
    assert certification.certified, certification.detail
    assert certification.fresh["score"] == sorting_score
    assert certification.fresh["accepted"] is True
    receipt = certification.fresh["receipt_digest"]
    bound = fx.sorting_candidate_claim(tmp_path, sorting_score, claimed_receipt_digest=receipt)
    second = certify_result(bound, tmp_path)
    assert second.certified
    assert certify_result(bound, tmp_path).to_json() == second.to_json()


def test_benchmark_claim_mismatches(tmp_path, sorting_score):
    wrong_score = fx.sorting_candidate_claim(tmp_path, quantize(0.5, fx.PRECISION))
    assert _reason(certify_result(wrong_score, tmp_path)) == "claimed_value_mismatch"
    wrong_receipt = fx.sorting_candidate_claim(tmp_path, sorting_score, claimed_receipt_digest="a" * 64)
    assert _reason(certify_result(wrong_receipt, tmp_path)) == "receipt_mismatch"
    unknown = fx.sorting_candidate_claim(tmp_path, sorting_score, benchmark="nope")
    assert _reason(certify_result(unknown, tmp_path)) == "unknown_benchmark"
    unquantized = fx.sorting_candidate_claim(tmp_path, "1")
    assert _reason(certify_result(unquantized, tmp_path)) == "claim_malformed"


def test_undeclared_candidate_file_is_rejected(tmp_path, sorting_score):
    claim = fx.sorting_candidate_claim(tmp_path, sorting_score)
    (tmp_path / "candidate" / "helper.py").write_text("X = 1\n", encoding="utf-8")
    assert _reason(certify_result(claim, tmp_path)) == "artifact_undeclared"


def test_broken_candidate_cannot_be_certified(tmp_path, sorting_score):
    claim = fx.sorting_candidate_claim(tmp_path, sorting_score)
    (tmp_path / "candidate" / "main.py").write_text("def sort_list(lst):\n    return list(lst)\n", encoding="utf-8")
    certification = certify_result(fx.rehash_claim(claim, tmp_path), tmp_path)
    assert not certification.certified
    assert _reason(certification) in {"claimed_value_mismatch", "fresh_check_failed", "acceptance_mismatch"}
