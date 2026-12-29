"""Offline tests for the Appendix B target registry (#263, part 2)."""

from __future__ import annotations

import copy
import json

import pytest

from libreevolve.problems.benchmarks.appendix_b_registry import (
    EVIDENCE_LABEL,
    REGISTRY_ISSUE_CODES,
    REGISTRY_PATH,
    compare_outcome_to_row,
    load_appendix_b_registry,
    resolve_verifier,
    validate_appendix_b_registry,
)
from libreevolve.problems.benchmarks.math_outcomes import build_math_outcome, verify_math_outcome
from libreevolve.problems.benchmarks.result_certification import certify_result
from tests import _benchmark_evidence_fixtures as fx


def _raw():
    return json.loads(REGISTRY_PATH.read_text(encoding="utf-8"))


def _codes(issues) -> set[str]:
    return {item.code for item in issues}


def test_bundled_registry_is_valid_and_labelled_as_targets():
    registry = load_appendix_b_registry()
    raw = _raw()
    assert raw["evidence_label"] == EVIDENCE_LABEL
    assert len(registry.families) == 13
    assert [family.section_id for family in registry.families] == [f"B.{i}" for i in range(1, 14)]
    assert registry.digest == load_appendix_b_registry().digest


def test_every_linked_verifier_exists_in_main():
    registry = load_appendix_b_registry()
    linked = [row.local_verifier for row in registry.rows() if row.local_verifier]
    assert linked and all(resolve_verifier(ref) is not None for ref in linked)
    assert resolve_verifier("os:system") is None
    assert resolve_verifier("libreevolve.problems.benchmarks.geometry_validators:nope") is None


def test_hexagon_packing_verifier_registered_for_both_sizes():
    from libreevolve.problems.benchmarks.hexagon_packing import verify_hexagon_packing

    family = next(f for f in load_appendix_b_registry().families if f.section_id == "B.7")
    assert family.local_status == "verifier_only"
    assert {dict(row.parameters)["n"] for row in family.rows} == {11, 12}
    for row in family.rows:
        assert row.local_benchmark is None
        assert resolve_verifier(row.local_verifier) is verify_hexagon_packing
        assert row.local_verifier == "libreevolve.problems.benchmarks.hexagon_packing:verify_hexagon_packing"


def test_distance_ratio_rows_link_only_to_the_exact_verifier() -> None:
    from libreevolve.problems.benchmarks.combinatorial_geometry import verify_distance_ratio

    family = next(f for f in load_appendix_b_registry().families if f.section_id == "B.8")
    assert family.local_status == "verifier_only"
    assert {row.row_id for row in family.rows} == {"b8_n16_d2_ratio_sq", "b8_n14_d3_ratio_sq"}
    for row in family.rows:
        assert row.local_benchmark is None
        assert row.quantity == "squared_distance_ratio" and row.direction == "minimize"
        assert row.local_verifier is not None
        assert resolve_verifier(row.local_verifier) is verify_distance_ratio


def test_paper_values_keep_their_stated_precision():
    row = load_appendix_b_registry().row("b2_c2_lower")
    assert (row.prior.value, row.prior.precision) == ("0.88922", 5)
    assert (row.reported.value, row.reported.precision) == ("0.8962", 4)


@pytest.mark.parametrize(
    ("mutate", "code"),
    [
        (lambda r: r.__setitem__("evidence_label", "verified"), "invalid_evidence_label"),
        (lambda r: r["families"][0]["rows"][0]["reported"].__setitem__("value", "1.6000"),
         "reported_not_an_improvement"),
        (lambda r: r["families"][0]["rows"][0]["prior"].__setitem__("value", "1.50980"),
         "value_not_quantized"),
        (lambda r: r["families"][1]["rows"][0].__setitem__("row_id", "b1_c1_upper"), "duplicate_id"),
        (lambda r: r["families"][0]["rows"][0].__setitem__("local_verifier", "os:system"), "unknown_verifier"),
        (lambda r: r["families"][0]["rows"][0].__setitem__("local_benchmark", "nope"), "unknown_benchmark"),
        (lambda r: r["families"][0].__setitem__("local_status", "implemented_smoke"), "local_status_mismatch"),
        (lambda r: r.__setitem__("schema", "libreevolve.alphaevolve_appendix_b_registry.v1"), "invalid_schema"),
    ],
)
def test_registry_tampering_is_typed(mutate, code):
    raw = copy.deepcopy(_raw())
    mutate(raw)
    registry, issues = validate_appendix_b_registry(raw)
    assert registry is None and code in _codes(issues)
    assert _codes(issues) <= REGISTRY_ISSUE_CODES


def _kissing_outcome(value=593, tier="fixture", **kwargs):
    return build_math_outcome(
        instance_id="b11_d11_lower", problem_family="kissing_number_d11", evidence_tier=tier,
        direction="maximize", precision=0, value=value, prior_best=592, **kwargs,
    )


def test_comparison_without_outcome_or_proof_is_never_verified():
    row = load_appendix_b_registry().row("b11_d11_lower")
    assert compare_outcome_to_row(row, None)["status"] == "no_local_outcome"
    claimed = compare_outcome_to_row(row, _kissing_outcome())
    assert claimed["status"] == "local_claim_unverified"
    assert (claimed["vs_prior"], claimed["vs_reported"]) == ("improved", "matched")


def test_comparison_rounds_to_each_paper_value_precision():
    row = load_appendix_b_registry().row("b2_c2_lower")
    outcome = build_math_outcome(
        instance_id="b2_c2_lower", problem_family="autocorrelation_c2", evidence_tier="synthetic",
        direction="maximize", precision=6, value=0.896213,
    )
    record = compare_outcome_to_row(row, outcome)
    assert record["vs_prior"] == "improved" and record["vs_reported"] == "matched"
    coarse = build_math_outcome(
        instance_id="b2_c2_lower", problem_family="autocorrelation_c2", evidence_tier="synthetic",
        direction="maximize", precision=2, value=0.9,
    )
    assert compare_outcome_to_row(row, coarse)["vs_reported"] == "not_comparable_precision"


def test_wrong_row_or_direction_raises():
    row = load_appendix_b_registry().row("b11_d11_lower")
    with pytest.raises(ValueError):
        compare_outcome_to_row(load_appendix_b_registry().row("b1_c1_upper"), _kissing_outcome())
    flipped = build_math_outcome(
        instance_id="b11_d11_lower", problem_family="kissing_number_d11", evidence_tier="fixture",
        direction="minimize", precision=0, value=593,
    )
    with pytest.raises(ValueError):
        compare_outcome_to_row(row, flipped)


def _rank_claim_for_row(tmp_path, tier="fixture"):
    # Reuse the exact Strassen certificate as the certified claim behind a
    # fictional row-shaped outcome: only the proof binding is under test.
    return fx.strassen_claim(tmp_path, evidence_tier=tier)


def test_verified_label_requires_a_rechecked_binding(tmp_path):
    raw = copy.deepcopy(_raw())
    raw["families"].append({
        "family_id": "fictional_rank_family", "section_id": "B.99", "title": "Fictional rank row",
        "local_status": "planned",
        "rows": [{
            "row_id": "fictional_rank_row", "quantity": "upper_bound", "parameters": {}, "direction": "minimize",
            "prior": {"value": "8", "precision": 0}, "reported": {"value": "7", "precision": 0},
            "local_verifier": None, "local_benchmark": None,
        }],
    })
    registry, issues = validate_appendix_b_registry(raw)
    assert registry is not None, issues
    row = registry.row("fictional_rank_row")
    claim = _rank_claim_for_row(tmp_path)
    certification = certify_result(claim, tmp_path)
    outcome = build_math_outcome(
        instance_id="fictional_rank_row", problem_family="fictional_rank_family", evidence_tier="fixture",
        direction="minimize", precision=0, value=7,
    )
    verified = verify_math_outcome(outcome, certification, claim)
    record = compare_outcome_to_row(row, verified, certification=certification, claim=claim)
    assert record["status"] == "verified_fixture" and record["vs_reported"] == "matched"
    assert compare_outcome_to_row(row, verified)["status"] == "verification_not_reproducible"
    tampered = dict(claim, claimed_rank=6)
    assert compare_outcome_to_row(row, verified, certification=certification, claim=tampered)["status"] == (
        "verification_not_reproducible"
    )

    provenance = fx.write_fictional_live_run(tmp_path)
    live_claim = _rank_claim_for_row(tmp_path, tier="live_model")
    live_cert = certify_result(live_claim, tmp_path)
    live = build_math_outcome(
        instance_id="fictional_rank_row", problem_family="fictional_rank_family", evidence_tier="live_model",
        direction="minimize", precision=0, value=7, live_provenance=provenance,
    )
    live_verified = verify_math_outcome(live, live_cert, live_claim, live_root=tmp_path)
    assert compare_outcome_to_row(row, live_verified, certification=live_cert, claim=live_claim)["status"] == (
        "verification_not_reproducible"
    )
    assert compare_outcome_to_row(
        row, live_verified, certification=live_cert, claim=live_claim, live_root=tmp_path
    )["status"] == "verified_live_model"


def test_comparison_record_is_byte_identical():
    row = load_appendix_b_registry().row("b12_n26_sum_radii")
    outcome = build_math_outcome(
        instance_id="b12_n26_sum_radii", problem_family="circle_packing_square", evidence_tier="synthetic",
        direction="maximize", precision=6, value=2.6340001,
    )
    first = json.dumps(compare_outcome_to_row(row, outcome), sort_keys=True)
    assert first == json.dumps(compare_outcome_to_row(row, outcome), sort_keys=True)
    assert json.loads(first)["vs_prior"] == "matched"
