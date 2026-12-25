"""Offline tests for typed, gated systems result records (#263)."""

from __future__ import annotations

import json

import pytest

from libreevolve.problems.benchmarks._evidence import hash_file
from libreevolve.problems.benchmarks._outcome_proof import OutcomePromotionError
from libreevolve.problems.benchmarks.result_certification import certify_result
from libreevolve.problems.benchmarks.systems_results import (
    SYSTEMS_ISSUE_CODES,
    validate_systems_result,
    verify_systems_result,
)
from tests import _benchmark_evidence_fixtures as fx


def _gate_artifacts(root):
    for name in ("metrics.json", "heldout.json", "reference.json"):
        fx.write_json(root / "gates" / name, {"gate": name, "fictional": True})
    return {
        name: {"status": "passed", "artifact_path": f"gates/{file}", "artifact_sha256": hash_file(root / "gates" / file)}
        for name, file in (
            ("optimization", "metrics.json"),
            ("heldout", "heldout.json"),
            ("reference_correctness", "reference.json"),
        )
    }


def _record(root, **overrides):
    record = {
        "schema": "libreevolve.systems_result.v1",
        "result_id": "mm-2x2-rank",
        "domain": "systems",
        "benchmark": "matrix_multiplication",
        "evidence_tier": "fixture",
        "metrics": [
            {"name": "latency_ms", "direction": "minimize", "precision": 3, "value": "9.000", "baseline": "12.000"},
            {"name": "rank", "direction": "minimize", "precision": 0, "value": "7", "baseline": "8"},
        ],
        "primary_metric": "rank",
        "gates": _gate_artifacts(root),
        "status": "claimed",
        "certification_digest": None,
        "live_provenance": None,
    }
    record.update(overrides)
    return record


def _codes(items) -> set[str]:
    return {item.code for item in items}


def test_ready_result_rehashes_gate_artifacts(tmp_path):
    validation = validate_systems_result(_record(tmp_path), artifact_root=tmp_path)
    assert validation.ok and validation.ready, (validation.issues, validation.blockers)
    metrics = {item["name"]: item for item in validation.to_record()["metrics"]}
    assert metrics["latency_ms"]["relative_improvement_percent"] == "25.0000"
    assert metrics["rank"]["comparison"] == "improved"


def test_without_artifact_root_a_result_is_never_ready(tmp_path):
    validation = validate_systems_result(_record(tmp_path))
    assert validation.ok and not validation.ready
    assert _codes(validation.blockers) == {"gate_artifacts_not_checked"}


def test_tampered_gate_evidence_blocks_readiness(tmp_path):
    record = _record(tmp_path)
    (tmp_path / "gates" / "heldout.json").write_text("{}", encoding="utf-8")
    (tmp_path / "gates" / "reference.json").unlink()
    validation = validate_systems_result(record, artifact_root=tmp_path)
    assert _codes(validation.blockers) == {"gate_artifact_digest_mismatch", "gate_artifact_missing"}


def test_domain_gate_requirements(tmp_path):
    record = _record(tmp_path, domain="scheduling")
    record["gates"]["heldout"] = {"status": "not_applicable", "artifact_path": None, "artifact_sha256": None}
    validation = validate_systems_result(record, artifact_root=tmp_path)
    assert validation.ok and not validation.ready
    assert _codes(validation.blockers) == {"domain_gate_not_passed"}
    record = _record(tmp_path, domain="kernel")
    record["gates"]["optimization"] = {"status": "failed", "artifact_path": None, "artifact_sha256": None}
    assert "optimization_not_passed" in _codes(validate_systems_result(record, artifact_root=tmp_path).blockers)


@pytest.mark.parametrize(
    ("mutate", "code"),
    [
        (lambda r: r["gates"].__setitem__("heldout", {"status": "passed", "artifact_path": None, "artifact_sha256": None}),
         "passed_gate_without_artifact"),
        (lambda r: r.__setitem__("domain", "datacenter"), "unknown_domain"),
        (lambda r: r.__setitem__("primary_metric", "throughput"), "unknown_primary_metric"),
        (lambda r: r["metrics"][1].__setitem__("value", "7.0"), "value_not_quantized"),
        (lambda r: r.__setitem__("metrics", list(reversed(r["metrics"]))), "invalid_metric"),
        (lambda r: r.__setitem__("status", "verified"), "verified_without_certification"),
        (lambda r: r.__setitem__("live_provenance", {"manifest_path": "x"}), "live_provenance_not_allowed"),
        (lambda r: r["gates"].pop("heldout"), "invalid_gate"),
    ],
)
def test_invalid_records_are_typed(tmp_path, mutate, code):
    record = _record(tmp_path)
    mutate(record)
    validation = validate_systems_result(record, artifact_root=tmp_path)
    assert not validation.ok and code in _codes(validation.issues)
    assert _codes(validation.issues) <= SYSTEMS_ISSUE_CODES


def test_verified_needs_ready_gates_and_a_bound_certification(tmp_path):
    claim = fx.strassen_claim(tmp_path)
    certification = certify_result(claim, tmp_path)
    result = validate_systems_result(_record(tmp_path), artifact_root=tmp_path).result
    verified = verify_systems_result(result, certification, claim, artifact_root=tmp_path)
    assert verified.status == "verified" and verified.certification_digest == certification.digest
    again = validate_systems_result(verified.to_record(), artifact_root=tmp_path)
    assert again.ready and again.result == verified

    wrong_value = validate_systems_result(
        _record(tmp_path, primary_metric="latency_ms"), artifact_root=tmp_path
    ).result
    with pytest.raises(OutcomePromotionError) as info:
        verify_systems_result(wrong_value, certification, claim, artifact_root=tmp_path)
    assert info.value.reason == "certification_value_mismatch"

    (tmp_path / "gates" / "metrics.json").write_text("{}", encoding="utf-8")
    with pytest.raises(OutcomePromotionError) as info:
        verify_systems_result(result, certification, claim, artifact_root=tmp_path)
    assert info.value.reason == "certification_not_passed"


def test_live_systems_result_needs_provenance(tmp_path):
    provenance = fx.write_fictional_live_run(tmp_path)
    claim = fx.strassen_claim(tmp_path, evidence_tier="live_model")
    certification = certify_result(claim, tmp_path)
    bare = validate_systems_result(_record(tmp_path, evidence_tier="live_model"), artifact_root=tmp_path).result
    with pytest.raises(OutcomePromotionError) as info:
        verify_systems_result(bare, certification, claim, artifact_root=tmp_path, live_root=tmp_path)
    assert info.value.reason == "live_provenance_missing"
    live = validate_systems_result(
        _record(tmp_path, evidence_tier="live_model", live_provenance=provenance), artifact_root=tmp_path
    ).result
    verified = verify_systems_result(live, certification, claim, artifact_root=tmp_path, live_root=tmp_path)
    assert verified.status == "verified" and verified.live_provenance is not None


def test_validation_json_is_byte_identical(tmp_path):
    record = _record(tmp_path)
    first = validate_systems_result(record, artifact_root=tmp_path).to_json()
    second = validate_systems_result(json.loads(json.dumps(record)), artifact_root=tmp_path).to_json()
    assert first == second and json.loads(first)["ready"] is True
