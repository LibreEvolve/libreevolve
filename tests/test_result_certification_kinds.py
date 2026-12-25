"""Offline tests for the part-2 claim kinds of result certification (#263)."""

from __future__ import annotations

from decimal import Decimal, localcontext
from fractions import Fraction

import pytest

from libreevolve.problems.benchmarks._evidence import hash_file, quantize
from libreevolve.problems.benchmarks.appendix_b_registry import compare_outcome_to_row, load_appendix_b_registry
from libreevolve.problems.benchmarks.combinatorial_geometry import (
    baseline_heilbronn,
    construction_record,
    verify_heilbronn,
)
from libreevolve.problems.benchmarks.math_outcomes import build_math_outcome, verify_math_outcome
from libreevolve.problems.benchmarks.result_certification import CLAIM_SCHEMA, certify_result
from tests import _benchmark_evidence_fixtures as fx
from tests.benchmarks.test_matrix_rank_witness import strassen_witness

PRECISION = 6


def _reason(certification):
    return None if certification.reason is None else certification.reason.value


def _witness_claim(root, witness_record, **overrides):
    fx.write_json(root / "witness.json", witness_record)
    claim = {
        "schema": CLAIM_SCHEMA,
        "claim_id": "strassen-witness",
        "kind": "tensor_rank_witness",
        "evidence_tier": "fixture",
        "witness_path": "witness.json",
        "field": "Z",
        "expected_shape": [2, 2, 2],
        "claimed_rank": 7,
        "artifacts": {"witness.json": hash_file(root / "witness.json")},
    }
    claim.update(overrides)
    return claim


def test_tensor_rank_witness_is_reverified(tmp_path):
    certification = certify_result(_witness_claim(tmp_path, strassen_witness().to_record()), tmp_path)
    assert certification.certified, certification.detail
    assert certification.fresh["claimed_rank"] == 7 and certification.fresh["valid"] is True


def test_broken_or_misclaimed_witness_fails(tmp_path):
    record = strassen_witness().to_record()
    record["u"][0][0] = 2
    assert _reason(certify_result(_witness_claim(tmp_path, record), tmp_path)) == "fresh_check_failed"
    good = strassen_witness().to_record()
    assert _reason(certify_result(_witness_claim(tmp_path, good, claimed_rank=8), tmp_path)) == (
        "claimed_value_mismatch"
    )
    assert _reason(certify_result(_witness_claim(tmp_path, good, field="Zmod7"), tmp_path)) == "claim_malformed"


def _heilbronn_value(n=11):
    exact = verify_heilbronn(baseline_heilbronn(n, "triangle"), "triangle").exact_value
    assert isinstance(exact, Fraction)
    with localcontext() as context:
        context.prec = 60
        value = quantize(str(Decimal(exact.numerator) / Decimal(exact.denominator)), PRECISION)
    return value, exact


def _geometry_claim(root, claimed_value, **overrides):
    fx.write_json(
        root / "heilbronn.json",
        construction_record("heilbronn", baseline_heilbronn(11, "triangle"), domain="triangle"),
    )
    claim = {
        "schema": CLAIM_SCHEMA,
        "claim_id": "heilbronn-triangle-n11-baseline",
        "kind": "geometry_construction",
        "evidence_tier": "synthetic",
        "problem": "heilbronn",
        "construction_path": "heilbronn.json",
        "score_precision": PRECISION,
        "claimed_value": claimed_value,
        "artifacts": {"heilbronn.json": hash_file(root / "heilbronn.json")},
    }
    claim.update(overrides)
    return claim


def test_geometry_construction_is_reverified_exactly(tmp_path):
    expected, _ = _heilbronn_value()
    certification = certify_result(_geometry_claim(tmp_path, expected), tmp_path)
    assert certification.certified, certification.detail
    assert certification.fresh["value_quantized"] == expected
    assert "approx_value" not in certification.fresh
    assert certify_result(_geometry_claim(tmp_path, expected), tmp_path).to_json() == certification.to_json()


def test_geometry_value_or_problem_mismatch_fails(tmp_path):
    assert _reason(certify_result(_geometry_claim(tmp_path, "0.500000"), tmp_path)) == "claimed_value_mismatch"
    value, _ = _heilbronn_value()
    wrong_problem = _geometry_claim(tmp_path, value, problem="spherical_code")
    assert _reason(certify_result(wrong_problem, tmp_path)) == "claimed_value_mismatch"
    assert _reason(certify_result(_geometry_claim(tmp_path, "0.5"), tmp_path)) == "claim_malformed"


def test_heilbronn_baseline_compares_against_the_appendix_b_row(tmp_path):
    # The deterministic baseline is far below the paper's target; the
    # comparison must say so, with a re-checked synthetic proof.
    certification_value, _ = _heilbronn_value()
    claim = _geometry_claim(tmp_path, certification_value)
    certification = certify_result(claim, tmp_path)
    assert certification.certified
    row = load_appendix_b_registry().row("b9_n11_min_area")
    outcome = build_math_outcome(
        instance_id=row.row_id, problem_family=row.family_id, evidence_tier="synthetic",
        direction="maximize", precision=PRECISION, value=certification_value,
    )
    verified = verify_math_outcome(outcome, certification, claim)
    record = compare_outcome_to_row(row, verified, certification=certification, claim=claim)
    assert record["status"] == "verified_synthetic"
    assert record["vs_reported"] == "worse"


@pytest.mark.parametrize("kind", ["tensor_rank_witness", "geometry_construction"])
def test_missing_cited_artifact_is_undeclared(tmp_path, kind):
    if kind == "tensor_rank_witness":
        claim = _witness_claim(tmp_path, strassen_witness().to_record(), witness_path="other.json")
    else:
        claim = _geometry_claim(tmp_path, "0.000000", construction_path="other.json")
    assert _reason(certify_result(claim, tmp_path)) == "artifact_undeclared"
