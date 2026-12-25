"""Tests for the scripted four-seed matrix evolution fixture and its bundle."""

from __future__ import annotations

import json
from pathlib import Path
import random

from libreevolve.problems.benchmarks.matrix_cascade_fixture import (
    FIXTURE_SEEDS,
    CascadeRejection,
    STRASSEN_TERMS,
)
from libreevolve.problems.benchmarks.matrix_certification import (
    CertificationFailure,
    MatrixDecomposition,
    verify_certificate_record,
)
from libreevolve.problems.benchmarks.matrix_evolution_fixture import (
    MATRIX_EVOLUTION_ARTIFACT_DIR,
    STRASSEN_BUNDLE_DIR,
    matrix_evolution_fixture_artifacts,
    run_matrix_evolution_seed,
    validate_matrix_evolution_fixture,
)

TYPED_REASONS = {r.value for r in CascadeRejection} | {r.value for r in CertificationFailure}


def test_each_seed_retains_certified_strassen_with_lineage():
    orders = set()
    for seed in FIXTURE_SEEDS:
        run = run_matrix_evolution_seed(seed)
        assert run["fixture"] is True and run["llm_calls"] == 0
        assert run["fixture_mode"] == "scripted_control"
        final = run["final"]
        assert final["rank"] == 7
        assert final["certificate"]["certified"] is True
        assert final["lineage"] == [run["history"][0]["candidate_id"]]
        expected = MatrixDecomposition.from_terms(
            [[list(f) for f in t] for t in STRASSEN_TERMS], n=2, m=2, p=2, field="Z"
        ).to_record()
        assert final["decomposition"] == expected
        orders.add(tuple(run["proposal_order"]))
        promoted = [row for row in run["history"][1:] if row["promoted"]]
        assert [row["proposal"] for row in promoted] == ["strassen_rank7"]
        for row in run["history"][1:]:
            if not row["promoted"]:
                assert row["reason"] in TYPED_REASONS
                assert row["failed_stage"] is not None
            assert row["best_rank_after"] in (7, 8)
    assert len(orders) > 1


def test_proposals_after_strassen_face_the_rank7_bound():
    run = run_matrix_evolution_seed(0)
    found = next(r["generation"] for r in run["history"] if r["proposal"] == "strassen_rank7")
    for row in run["history"]:
        if row["proposal"].startswith("naive_rank8"):
            assert row["reason"] == CascadeRejection.RANK_NOT_IMPROVING.value
            assert row["failed_stage"] == "rank_promotion"
        if row["generation"] > found:
            assert row["best_rank_after"] == 7


def test_does_not_touch_process_random_state():
    random.seed(99)
    before = random.getstate()
    run_matrix_evolution_seed(1)
    assert random.getstate() == before


def test_committed_artifacts_match_a_fresh_run():
    assert validate_matrix_evolution_fixture() == []


def test_drift_is_detected(tmp_path: Path):
    fresh = matrix_evolution_fixture_artifacts()
    moved = {}
    for path, text in fresh.items():
        target = tmp_path / path.parent.name / path.name
        moved[target] = text
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8", newline="\n")
    victim = next(p for p in moved if p.name == "evolution_seed_3.json")
    victim.write_text(victim.read_text(encoding="utf-8").replace('"rank": 7', '"rank": 6'), encoding="utf-8")
    codes = [issue.code for issue in validate_matrix_evolution_fixture(moved)]
    assert codes == ["artifact_drift"]


def test_publication_bundle_reverifies_independently():
    algorithm = json.loads((STRASSEN_BUNDLE_DIR / "algorithm.json").read_text(encoding="utf-8"))
    certificate = json.loads((STRASSEN_BUNDLE_DIR / "certificate.json").read_text(encoding="utf-8"))
    verdict = verify_certificate_record(certificate, algorithm, expected_shape=(2, 2, 2), max_rank=7)
    assert verdict.certified
    assert verdict.claimed_rank == 7 and verdict.field == "Z"
    tampered = json.loads(json.dumps(algorithm))
    tampered["w"][0][3] = 0
    assert (
        verify_certificate_record(certificate, tampered).reason
        is CertificationFailure.RECONSTRUCTION_MISMATCH
    )
    understated = {**algorithm, "claimed_rank": 6}
    assert (
        verify_certificate_record(certificate, understated).reason
        is CertificationFailure.CLAIMED_RANK_BELOW_FACTORS
    )


def test_report_labels():
    report = json.loads(
        (MATRIX_EVOLUTION_ARTIFACT_DIR / "evolution_fixture_report.json").read_text(encoding="utf-8")
    )
    assert report["fixture"] is True and report["claim_ready"] is False
    assert report["llm_calls"] == 0
    assert "No model is called" in report["claim_boundary"]
    assert [row["final_rank"] for row in report["per_seed"]] == [7] * len(FIXTURE_SEEDS)
