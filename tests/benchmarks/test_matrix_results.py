"""Offline tests for matrix result reports, bundles and evidence schemas (#829).

The positive bundle uses the classical Strassen (1969) rank-7 scheme already
pinned on ``main`` by #709. No new rank result is claimed and nothing here
calls a model or the network.
"""

from __future__ import annotations

import copy
from fractions import Fraction
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys

import pytest

from libreevolve.problems.benchmarks import matrix_results as mr
from libreevolve.problems.benchmarks.matrix_artifact_identity import (
    canonical_json_bytes,
    digest_and_size,
    file_digest_and_size,
    matrix_artifact_inventory_record,
    validate_artifact_source_rights,
)
from libreevolve.problems.benchmarks.matrix_certification import certify_record

STRASSEN_DIR = (
    Path(mr.__file__).resolve().parent
    / "artifacts"
    / "strassen_2x2_publication_bundle"
    / "matrix"
    / "mm_2x2x2"
)
RIGHTS = {"origin": "libreevolve_generated", "license": "Apache-2.0", "redistributable": True}


def codes(result: object) -> set[str]:
    return {issue.code for issue in result.issues}  # type: ignore[attr-defined]


def _artifact(root: Path, kind: str, relative: str) -> dict[str, object]:
    sha, size = file_digest_and_size(root / relative, "lf_normalized")
    return {
        "kind": kind,
        "path": relative,
        "sha256": sha,
        "bytes": size,
        "digest_policy": "lf_normalized",
        "source_rights": dict(RIGHTS),
    }


@pytest.fixture
def strassen_root(tmp_path: Path) -> Path:
    root = tmp_path / "bundle"
    target = root / "matrix" / "mm_2x2x2"
    target.mkdir(parents=True)
    for name in ("algorithm.json", "certificate.json"):
        shutil.copyfile(STRASSEN_DIR / name, target / name)
    return root


def strassen_report(root: Path, **overrides: object) -> dict[str, object]:
    certificate_sha, _ = file_digest_and_size(
        root / "matrix/mm_2x2x2/certificate.json", "lf_normalized"
    )
    report: dict[str, object] = {
        "schema": mr.MATRIX_RESULT_SCHEMA,
        "target_suite": mr.APPENDIX_A_TARGET_SUITE,
        "target_id": "mm_2x2x2",
        "dimensions": [2, 2, 2],
        "evidence_status": "verified_offline",
        "certification_field": "Z",
        "seed_count": 2,
        "best_rank": 7,
        "hit_count": 2,
        "hit_fraction": 1.0,
        "alphaevolve_comparable": True,
        "coefficient_domain": "integer",
        "exactness_certificate": {
            "status": "verified",
            "method": "libreevolve.matrix_certification.certify_record",
            "certificate_sha256": certificate_sha,
        },
        "seed_results": [
            {"seed": 0, "rank": 7, "achieved_best_rank": True, "exact": True},
            {"seed": 1, "rank": 7, "achieved_best_rank": True, "exact": True},
        ],
        "artifacts": [
            _artifact(root, "algorithm", "matrix/mm_2x2x2/algorithm.json"),
            _artifact(root, "certificate", "matrix/mm_2x2x2/certificate.json"),
        ],
    }
    report.update(overrides)
    return report


# --- artifact identity --------------------------------------------------------


def test_canonical_json_rejects_non_finite_and_is_stable() -> None:
    assert canonical_json_bytes({"b": 1, "a": [1, 2]}) == b'{\n  "a": [\n    1,\n    2\n  ],\n  "b": 1\n}\n'
    with pytest.raises(ValueError):
        canonical_json_bytes({"x": float("nan")})


def test_lf_normalized_digest_matches_across_line_endings() -> None:
    assert digest_and_size(b"a\r\nb\r\n", "lf_normalized") == digest_and_size(b"a\nb\n", "lf_normalized")
    assert digest_and_size(b"a\r\nb\r\n", "raw") != digest_and_size(b"a\nb\n", "raw")
    with pytest.raises(ValueError):
        digest_and_size(b"", "crlf")


def test_source_rights_validation() -> None:
    assert validate_artifact_source_rights(RIGHTS) == []
    assert set(validate_artifact_source_rights({})) == {"invalid_origin", "invalid_license", "not_redistributable"}
    third = {"origin": "third_party_redistributable", "license": "CC-BY-4.0", "redistributable": True}
    assert validate_artifact_source_rights(third) == ["missing_attribution"]
    assert validate_artifact_source_rights({**RIGHTS, "license": "MIT; rm -rf"}) == ["invalid_license"]


@pytest.mark.parametrize(
    "path",
    [
        "../escape.json",
        "matrix/../../escape.json",
        "/etc/passwd",
        "\\\\server\\share\\x.json",
        "C:/x.json",
        "C:\\x.json",
        "NUL.json",
        "a/b:stream",
        "",
        None,
    ],
)
def test_inventory_rejects_path_traversal(tmp_path: Path, path: object) -> None:
    record = matrix_artifact_inventory_record(
        {"kind": "algorithm", "path": path, "sha256": "0" * 64, "bytes": 1, "source_rights": RIGHTS},
        tmp_path,
    )
    assert record["status"] == "unsafe_path"
    assert record["issues"] == ["invalid_artifact_path"]


@pytest.mark.skipif(not hasattr(os, "symlink"), reason="no symlink support")
def test_inventory_rejects_symlink_escape(tmp_path: Path) -> None:
    outside = tmp_path / "outside.json"
    outside.write_text("{}", encoding="utf-8")
    root = tmp_path / "root"
    root.mkdir()
    try:
        (root / "link.json").symlink_to(outside)
    except (OSError, NotImplementedError):
        pytest.skip("symlinks not permitted")
    sha, size = file_digest_and_size(outside)
    record = matrix_artifact_inventory_record(
        {"kind": "algorithm", "path": "link.json", "sha256": sha, "bytes": size, "source_rights": RIGHTS},
        root,
    )
    assert record["status"] == "unsafe_path"
    assert record["issues"] == ["artifact_path_outside_root"]


def test_inventory_record_statuses(tmp_path: Path) -> None:
    (tmp_path / "a.json").write_bytes(b"{}\n")
    sha, size = file_digest_and_size(tmp_path / "a.json")
    base = {"kind": "algorithm", "path": "a.json", "sha256": sha, "bytes": size, "source_rights": RIGHTS}
    assert matrix_artifact_inventory_record(base, tmp_path)["status"] == "verified"
    assert matrix_artifact_inventory_record({**base, "path": "b.json"}, tmp_path)["status"] == "missing_file"
    assert matrix_artifact_inventory_record({**base, "sha256": "f" * 64}, tmp_path)["status"] == "hash_mismatch"
    assert matrix_artifact_inventory_record({**base, "sha256": "F" * 64}, tmp_path)["status"] == "hash_mismatch"
    assert matrix_artifact_inventory_record({**base, "bytes": size + 1}, tmp_path)["status"] == "bytes_mismatch"
    assert matrix_artifact_inventory_record({**base, "bytes": True}, tmp_path)["status"] == "bytes_mismatch"
    no_rights = {k: v for k, v in base.items() if k != "source_rights"}
    assert matrix_artifact_inventory_record(no_rights, tmp_path)["status"] == "invalid_artifact"
    assert matrix_artifact_inventory_record({**base, "digest_policy": "x"}, tmp_path)["status"] == "invalid_artifact"
    assert matrix_artifact_inventory_record("nope", tmp_path)["status"] == "invalid_artifact"
    (tmp_path / "dir").mkdir()
    assert matrix_artifact_inventory_record({**base, "path": "dir"}, tmp_path)["status"] == "unsafe_path"


def test_inventory_crlf_checkout_verifies_only_with_lf_policy(tmp_path: Path) -> None:
    (tmp_path / "a.json").write_bytes(b'{\r\n  "x": 1\r\n}\r\n')
    sha, size = digest_and_size(b'{\n  "x": 1\n}\n')
    base = {"kind": "algorithm", "path": "a.json", "sha256": sha, "bytes": size, "source_rights": RIGHTS}
    assert matrix_artifact_inventory_record({**base, "digest_policy": "lf_normalized"}, tmp_path)["status"] == "verified"
    assert matrix_artifact_inventory_record(base, tmp_path)["status"] == "hash_mismatch"


# --- Appendix A targets -------------------------------------------------------


def test_appendix_a_targets_come_from_the_audit() -> None:
    records = mr.appendix_a_target_records()
    assert len(records) == 54
    assert records[0]["id"] == "mm_2x2x2"
    assert mr.appendix_a_target_by_id("mm_4x4x4")["alphaevolve_rank"] == 48
    assert mr.appendix_a_target_by_id("mm_9x9x9") is None
    assert mr.paper_complex_target_ids() == {"mm_3x4x7", "mm_4x4x4", "mm_4x4x8"}
    records[0]["id"] = "mutated"
    assert mr.appendix_a_target_records()[0]["id"] == "mm_2x2x2"


# --- result report ------------------------------------------------------------


def test_strassen_report_validates(strassen_root: Path) -> None:
    result = mr.validate_matrix_result_report(strassen_report(strassen_root))
    assert result.ok, result.issues
    assert result.alphaevolve_comparable
    assert result.hit_fraction == Fraction(1)


@pytest.mark.parametrize(
    "overrides, code",
    [
        ({"schema": "libreevolve.matrix_result_report.v0"}, "invalid_schema"),
        ({"target_id": "../x"}, "invalid_target_id"),
        ({"target_id": "mm_9x9x9", "dimensions": [9, 9, 9]}, "unknown_appendix_a_target"),
        ({"dimensions": [2, 2, 3]}, "target_dimensions_mismatch"),
        ({"dimensions": [2, 2]}, "invalid_dimensions"),
        ({"dimensions": [2, True, 2]}, "invalid_dimensions"),
        ({"evidence_status": "verified_live"}, "invalid_evidence_status"),
        ({"evidence_status": "contract_only"}, "comparable_claim_not_verified_offline"),
        ({"certification_field": "F4"}, "invalid_certification_field"),
        ({"hit_fraction": 0.5}, "invalid_hit_fraction"),
        ({"hit_fraction": float("nan")}, "invalid_hit_fraction"),
        ({"hit_fraction": True}, "invalid_hit_fraction"),
        ({"hit_count": 3}, "invalid_hit_count"),
        ({"coefficient_domain": "float"}, "non_publication_coefficient_domain"),
        ({"coefficient_domain": "complex"}, "invalid_coefficient_domain"),
        ({"seed_count": 3}, "invalid_seed_result_count"),
        ({"best_rank": 6}, "inconsistent_best_rank"),
        ({"artifacts": []}, "invalid_artifacts"),
    ],
)
def test_report_rejections(strassen_root: Path, overrides: dict[str, object], code: str) -> None:
    result = mr.validate_matrix_result_report(strassen_report(strassen_root, **overrides))
    assert not result.ok
    assert code in codes(result)


def test_report_hit_fraction_uses_explicit_tolerance(strassen_root: Path) -> None:
    report = strassen_report(strassen_root, seed_count=3, hit_count=1)
    report["seed_results"] = [
        {"seed": 0, "rank": 7, "achieved_best_rank": True, "exact": True},
        {"seed": 1, "rank": 8, "achieved_best_rank": False, "exact": True},
        {"seed": 2, "rank": 9, "achieved_best_rank": False, "exact": True},
    ]
    for value in (1 / 3, "1/3", 0.3333333333334):
        assert mr.validate_matrix_result_report({**report, "hit_fraction": value}).ok
    bad = mr.validate_matrix_result_report({**report, "hit_fraction": 0.33333})
    assert "invalid_hit_fraction" in codes(bad)


def test_report_seed_flag_consistency(strassen_root: Path) -> None:
    report = strassen_report(strassen_root)
    report["seed_results"] = [
        {"seed": 0, "rank": 7, "achieved_best_rank": True, "exact": True},
        {"seed": 0, "rank": 7, "achieved_best_rank": False, "exact": False},
    ]
    found = codes(mr.validate_matrix_result_report(report))
    assert {"duplicate_seed", "inconsistent_seed_hit_flag", "invalid_seed_hit_count", "paper_claim_seed_not_exact"} <= found


def test_report_comparable_needs_algorithm_and_certificate(strassen_root: Path) -> None:
    report = strassen_report(strassen_root)
    report["artifacts"] = report["artifacts"][:1]  # type: ignore[index]
    assert "missing_publication_artifact" in codes(mr.validate_matrix_result_report(report))


def test_report_verified_offline_needs_exactness(strassen_root: Path) -> None:
    report = strassen_report(strassen_root, alphaevolve_comparable=False)
    report["exactness_certificate"] = {"status": "not_checked", "method": "none"}
    assert "verified_offline_without_exactness" in codes(mr.validate_matrix_result_report(report))
    report["evidence_status"] = "planned"
    assert mr.validate_matrix_result_report(report).ok


def test_report_loads_crlf_file(tmp_path: Path, strassen_root: Path) -> None:
    text = json.dumps(strassen_report(strassen_root), indent=2).replace("\n", "\r\n")
    path = tmp_path / "report.json"
    path.write_bytes(text.encode("utf-8"))
    assert mr.validate_matrix_result_report(path).ok
    path.write_text("[1]", encoding="utf-8")
    assert codes(mr.validate_matrix_result_report(path)) == {"invalid_shape"}
    path.write_text('{"x": NaN}', encoding="utf-8")
    assert codes(mr.validate_matrix_result_report(path)) == {"invalid_json"}
    assert codes(mr.validate_matrix_result_report(tmp_path / "missing.json")) == {"read_error"}


# --- publication bundle -------------------------------------------------------


def test_bundle_round_trip_and_recertification(strassen_root: Path) -> None:
    bundle = mr.build_matrix_publication_bundle(strassen_report(strassen_root), strassen_root)
    result = mr.validate_matrix_publication_bundle(bundle, strassen_root)
    assert result.ok, result.issues
    assert result.recertified and result.inventory_ok and result.alphaevolve_comparable
    assert str(strassen_root) not in json.dumps(bundle)
    assert bundle["inventory"]["verified_count"] == 2


def test_bundle_digest_is_deterministic_across_roots(tmp_path: Path) -> None:
    digests = set()
    files = set()
    for name in ("one", "two"):
        root = tmp_path / name / "bundle"
        (root / "matrix" / "mm_2x2x2").mkdir(parents=True)
        for item in ("algorithm.json", "certificate.json"):
            shutil.copyfile(STRASSEN_DIR / item, root / "matrix" / "mm_2x2x2" / item)
        bundle = mr.build_matrix_publication_bundle(strassen_report(root), root)
        digests.add(mr.bundle_digest(bundle))
        files.add((root / "report.json").read_bytes() + (root / "inventory.json").read_bytes())
    assert len(digests) == 1 and len(files) == 1
    assert len(next(iter(digests))) == 64


def test_bundle_validates_from_crlf_checkout(strassen_root: Path) -> None:
    bundle = mr.build_matrix_publication_bundle(strassen_report(strassen_root), strassen_root)
    for path in strassen_root.rglob("*.json"):
        # Normalize first: on a Windows autocrlf checkout the pinned files
        # are already CRLF, and a blind replace would produce \r\r\n.
        lf = path.read_bytes().replace(b"\r\n", b"\n")
        path.write_bytes(lf.replace(b"\n", b"\r\n"))
    bundle_path = strassen_root.parent / "bundle.json"
    bundle_path.write_bytes(json.dumps(bundle).encode("utf-8"))
    result = mr.validate_matrix_publication_bundle(bundle_path, strassen_root)
    assert result.ok, result.issues


def test_bundle_detects_tampered_algorithm(strassen_root: Path) -> None:
    bundle = mr.build_matrix_publication_bundle(strassen_report(strassen_root), strassen_root)
    algorithm = strassen_root / "matrix/mm_2x2x2/algorithm.json"
    record = json.loads(algorithm.read_text(encoding="utf-8"))
    record["w"][0][0] = 2
    algorithm.write_bytes(canonical_json_bytes(record))
    result = mr.validate_matrix_publication_bundle(bundle, strassen_root)
    assert not result.ok
    assert {"fresh_inventory_not_ok", "inventory_stale", "recertification_failed"} <= codes(result)


def test_bundle_recertifies_even_when_hashes_are_consistent(strassen_root: Path) -> None:
    algorithm = strassen_root / "matrix/mm_2x2x2/algorithm.json"
    record = json.loads(algorithm.read_text(encoding="utf-8"))
    record["w"][0][0] = 2
    algorithm.write_bytes(canonical_json_bytes(record))
    assert not certify_record(record).certified
    bundle = mr.build_matrix_publication_bundle(strassen_report(strassen_root), strassen_root)
    result = mr.validate_matrix_publication_bundle(bundle, strassen_root)
    assert "recertification_failed" in codes(result)
    assert "verified_offline_without_recertification" in codes(result)
    planned = strassen_report(strassen_root, evidence_status="planned", alphaevolve_comparable=False)
    bundle = mr.build_matrix_publication_bundle(planned, strassen_root)
    skipped = mr.validate_matrix_publication_bundle(bundle, strassen_root, recertify=False)
    assert skipped.ok and not skipped.recertified


def test_bundle_rank_field_and_domain_must_match_fresh_check(strassen_root: Path) -> None:
    report = strassen_report(strassen_root, certification_field="Q")
    result = mr.validate_matrix_publication_bundle(
        mr.build_matrix_publication_bundle(report, strassen_root), strassen_root
    )
    assert "recertified_field_mismatch" in codes(result)
    certificate = strassen_root / "matrix/mm_2x2x2/certificate.json"
    stored = json.loads(certificate.read_text(encoding="utf-8"))
    stored["claimed_rank"] = 6
    certificate.write_bytes(canonical_json_bytes(stored))
    result = mr.validate_matrix_publication_bundle(
        mr.build_matrix_publication_bundle(strassen_report(strassen_root), strassen_root), strassen_root
    )
    assert "certificate_mismatch" in codes(result)


def test_bundle_pinned_file_and_inventory_tampering(strassen_root: Path) -> None:
    bundle = mr.build_matrix_publication_bundle(strassen_report(strassen_root), strassen_root)
    (strassen_root / "report.json").write_bytes(b"{}\n")
    assert {"report_hash_mismatch", "report_bytes_mismatch", "report_file_mismatch"} <= codes(
        mr.validate_matrix_publication_bundle(bundle, strassen_root)
    )
    bundle = mr.build_matrix_publication_bundle(strassen_report(strassen_root), strassen_root)
    forged = copy.deepcopy(bundle)
    forged["inventory"]["verified_count"] = 3
    assert {"inventory_verified_count_mismatch", "inventory_stale", "inventory_file_mismatch"} <= codes(
        mr.validate_matrix_publication_bundle(forged, strassen_root)
    )
    forged = copy.deepcopy(bundle)
    forged["target_id"] = "mm_2x2x3"
    assert "target_id_mismatch" in codes(mr.validate_matrix_publication_bundle(forged, strassen_root))


@pytest.mark.parametrize("field", ["report_path", "inventory_path"])
@pytest.mark.parametrize("value", ["../report.json", "/tmp/report.json", "C:\\report.json", "missing.json"])
def test_bundle_rejects_unsafe_or_missing_pinned_paths(
    strassen_root: Path, field: str, value: str
) -> None:
    bundle = mr.build_matrix_publication_bundle(strassen_report(strassen_root), strassen_root)
    bundle[field] = value
    label = field.split("_")[0]
    found = codes(mr.validate_matrix_publication_bundle(bundle, strassen_root))
    assert found & {f"invalid_{label}_path", f"missing_{label}_file"}


def test_build_bundle_rejects_unsafe_paths(strassen_root: Path) -> None:
    report = strassen_report(strassen_root)
    with pytest.raises(ValueError):
        mr.build_matrix_publication_bundle(report, strassen_root, report_path="../r.json")
    with pytest.raises(ValueError):
        mr.build_matrix_publication_bundle(report, strassen_root, report_path="x.json", inventory_path="x.json")


def test_bundle_rejects_non_object(tmp_path: Path) -> None:
    assert codes(mr.validate_matrix_publication_bundle([1], tmp_path)) == {"invalid_shape"}


# --- near-integrality ---------------------------------------------------------


def test_near_integrality_diagnostics_exact_edges() -> None:
    d = mr.near_integrality_diagnostics([0.5, 1.5, -0.5, -2.5, 2.25], "integer", 1)
    assert d.rounded == (0, 2, 0, -2, 2)
    assert d.tie_indices == (0, 1, 2, 3)
    assert d.max_abs_error == Fraction(1, 2)
    h = mr.near_integrality_diagnostics([0.25, 0.75, -0.24, 0.1], "half_integer", "1/4")
    assert h.rounded_json() == [0, 1, 0, 0]
    assert h.tie_indices == (0, 1)
    assert h.max_abs_error == Fraction(1, 4) and h.within_tolerance
    # 0.1 is not exactly 1/10 in binary; the error is computed exactly.
    tiny = mr.near_integrality_diagnostics([1 + 1e-15], "integer", 0)
    assert tiny.max_abs_error == Fraction(1 + 1e-15) - 1 and not tiny.within_tolerance
    assert mr.near_integrality_diagnostics([-0.0], "integer", 0).rounded == (0,)
    assert mr.near_integrality_diagnostics(["7/2"], "half_integer", 0).within_tolerance
    for bad in ([float("inf")], [True], ["0.5"], [None]):
        with pytest.raises(ValueError):
            mr.near_integrality_diagnostics(bad, "integer", 1)
    with pytest.raises(ValueError):
        mr.near_integrality_diagnostics([1], "rational", 1)
    with pytest.raises(ValueError):
        mr.near_integrality_diagnostics([1], "integer", -1)


def near_evidence(**overrides: object) -> dict[str, object]:
    text = "Prefer near-integral coefficients for the matrix decomposition."
    evidence: dict[str, object] = {
        "schema": mr.MATRIX_NEAR_INTEGRALITY_SCHEMA,
        "target_suite": mr.APPENDIX_A_TARGET_SUITE,
        "target_id": "mm_2x2x2",
        "evidence_status": "verified_offline",
        "prompt_instruction": {
            "text": text,
            "prompt_sha256": hashlib.sha256(text.encode("utf-8")).hexdigest(),
            "source": "fixture",
        },
        "rounding_policy": {
            "target_domain": "half_integer",
            "method": "nearest",
            "max_abs_error": "1/100",
            "report_tolerance": 1e-12,
            "certificate_scope": "rounded_coefficients",
        },
        "candidate_records": [
            {
                "candidate_id": "c0",
                "raw_coefficients": [0.999, -0.501, 2.0, 0.004],
                "rounded_coefficients": [1, -0.5, 2, 0],
                "max_abs_rounding_error": 0.004,
                "exactness_certificate_ref": "matrix/mm_2x2x2/certificate.json",
            }
        ],
    }
    evidence.update(overrides)
    return evidence


def _candidate(**changes: object) -> list[dict[str, object]]:
    base = copy.deepcopy(near_evidence()["candidate_records"])  # type: ignore[arg-type]
    base[0].update(changes)
    return base


def test_near_integrality_evidence_validates() -> None:
    result = mr.validate_matrix_near_integrality_evidence(near_evidence())
    assert result.ok, result.issues
    assert (result.candidate_count, result.coefficient_count) == (1, 4)


@pytest.mark.parametrize(
    "overrides, code",
    [
        ({"candidate_records": _candidate(rounded_coefficients=[1, -0.5, 2, 0.25])}, "rounded_coefficient_not_half_integer"),
        ({"candidate_records": _candidate(rounded_coefficients=[1, -1, 2, 0])}, "rounded_coefficient_not_nearest"),
        ({"candidate_records": _candidate(rounded_coefficients=[1, 2, 0])}, "coefficient_count_mismatch"),
        ({"candidate_records": _candidate(raw_coefficients=[0.9, -0.5, 2, 0], max_abs_rounding_error=0.1)}, "rounding_error_exceeds_tolerance"),
        ({"candidate_records": _candidate(max_abs_rounding_error=0.0041)}, "max_abs_rounding_error_mismatch"),
        ({"candidate_records": _candidate(raw_coefficients=[float("nan"), 0, 0, 0])}, "invalid_raw_coefficient"),
        ({"candidate_records": _candidate(exactness_certificate_ref="")}, "missing_exactness_certificate_ref"),
        ({"candidate_records": _candidate(candidate_id="../c")}, "invalid_candidate_id"),
        ({"candidate_records": []}, "invalid_candidate_records"),
        ({"evidence_status": "live"}, "invalid_evidence_status"),
        ({"prompt_instruction": {"text": "round things", "prompt_sha256": "x", "source": ""}}, "missing_near_integral_instruction"),
        ({"rounding_policy": {"target_domain": "integer", "method": "nearest", "max_abs_error": -1, "report_tolerance": 0, "certificate_scope": "rounded_coefficients"}}, "invalid_max_abs_error"),
        ({"rounding_policy": {"target_domain": "rational", "method": "floor", "max_abs_error": 0, "report_tolerance": 0, "certificate_scope": "x"}}, "invalid_rounding_target_domain"),
        ({"target_id": "mm_99x1x1"}, "unknown_appendix_a_target"),
    ],
)
def test_near_integrality_rejections(overrides: dict[str, object], code: str) -> None:
    result = mr.validate_matrix_near_integrality_evidence(near_evidence(**overrides))
    assert not result.ok
    assert code in codes(result)


def test_near_integrality_tie_accepts_either_neighbour() -> None:
    policy = dict(near_evidence()["rounding_policy"])  # type: ignore[arg-type]
    policy.update(target_domain="integer", max_abs_error="1/2")
    for rounded in ([0, 2], [1, 1], [0, 1], [1, 2]):
        candidates = _candidate(raw_coefficients=[0.5, 1.5], rounded_coefficients=rounded, max_abs_rounding_error=0.5)
        result = mr.validate_matrix_near_integrality_evidence(
            near_evidence(rounding_policy=policy, candidate_records=candidates)
        )
        assert result.ok, (rounded, result.issues)


def test_near_integrality_contract_only_may_have_no_candidates() -> None:
    result = mr.validate_matrix_near_integrality_evidence(
        near_evidence(evidence_status="contract_only", candidate_records=[])
    )
    assert result.ok, result.issues


# --- sweep space --------------------------------------------------------------


def sweep_evidence(**overrides: object) -> dict[str, object]:
    evidence: dict[str, object] = {
        "schema": mr.MATRIX_SWEEP_SPACE_SCHEMA,
        "target_suite": mr.APPENDIX_A_TARGET_SUITE,
        "target_id": "mm_2x2x2",
        "evidence_status": "verified_offline",
        "source_ref": "arXiv:2506.13131v1 Figures 9a-9c",
        "search_program_ref": "programs/search.py",
        "hyperparameters": [
            {"name": "learning_rate", "distribution": "log_uniform", "low": 1e-4, "high": 1e-1},
            {"name": "init_scale", "distribution": "uniform", "low": 0, "high": 1},
            {"name": "steps", "distribution": "uniform", "low": 100, "high": 1000, "dtype": "int"},
            {"name": "optimizer", "distribution": "choice", "choices": ["adam", "sgd"]},
        ],
        "sampled_configurations": [
            {
                "configuration_id": "cfg0",
                "hyperparameters": {"learning_rate": 0.01, "init_scale": 0.5, "steps": 500, "optimizer": "adam"},
                "loss": 0.0,
                "rank": 7,
                "selected": True,
                "exactness_certificate_ref": "certificate.json",
                "final_decomposition_ref": "algorithm.json",
            },
            {
                "configuration_id": "cfg1",
                "hyperparameters": {"learning_rate": 0.1, "init_scale": 1, "steps": 100, "optimizer": "sgd"},
                "loss": 0.25,
                "rank": 8,
            },
        ],
        "winning_configuration_id": "cfg0",
    }
    evidence.update(overrides)
    return evidence


def _configs(index: int, **hyper: object) -> list[dict[str, object]]:
    configs = copy.deepcopy(sweep_evidence()["sampled_configurations"])  # type: ignore[arg-type]
    configs[index]["hyperparameters"].update(hyper)
    return configs


def test_sweep_space_validates() -> None:
    result = mr.validate_matrix_sweep_space_evidence(sweep_evidence())
    assert result.ok, result.issues
    assert (result.hyperparameter_count, result.sampled_configuration_count) == (4, 2)


@pytest.mark.parametrize(
    "overrides, code",
    [
        ({"sampled_configurations": _configs(0, learning_rate=0.5)}, "configuration_hyperparameter_out_of_range"),
        ({"sampled_configurations": _configs(0, steps=500.5)}, "invalid_configuration_hyperparameter_value"),
        ({"sampled_configurations": _configs(0, optimizer="rmsprop")}, "configuration_hyperparameter_not_in_choices"),
        ({"sampled_configurations": _configs(0, extra=1)}, "unknown_configuration_hyperparameter"),
        ({"winning_configuration_id": "cfg1"}, "winning_configuration_not_selected"),
        ({"winning_configuration_id": "cfg9"}, "unknown_winning_configuration"),
        ({"hyperparameters": [{"name": "x", "distribution": "uniform", "low": 1, "high": 1}]}, "invalid_hyperparameter_range"),
        ({"hyperparameters": [{"name": "x", "distribution": "log_uniform", "low": 0, "high": 1}]}, "invalid_hyperparameter_range"),
        ({"hyperparameters": [{"name": "x", "distribution": "choice", "choices": [0.1]}]}, "float_hyperparameter_choice"),
        ({"hyperparameters": [{"name": "x", "distribution": "normal"}]}, "invalid_hyperparameter_distribution"),
        ({"evidence_status": "planned"}, "unexecuted_sweep_has_samples"),
        ({"sampled_configurations": []}, "invalid_sampled_configurations"),
        ({"search_program_ref": " "}, "missing_search_program_ref"),
    ],
)
def test_sweep_space_rejections(overrides: dict[str, object], code: str) -> None:
    result = mr.validate_matrix_sweep_space_evidence(sweep_evidence(**overrides))
    assert not result.ok
    assert code in codes(result)


def test_sweep_space_contract_only_declares_space_without_samples() -> None:
    result = mr.validate_matrix_sweep_space_evidence(
        sweep_evidence(evidence_status="contract_only", sampled_configurations=[], winning_configuration_id=None)
    )
    assert result.ok, result.issues


def test_sweep_choice_does_not_confuse_bool_and_int() -> None:
    hyper = [{"name": "flag", "distribution": "choice", "choices": [1, 0]}]
    configs = [
        {
            "configuration_id": "a",
            "hyperparameters": {"flag": True},
            "loss": 0,
            "rank": 7,
            "selected": True,
            "exactness_certificate_ref": "c",
            "final_decomposition_ref": "d",
        }
    ]
    result = mr.validate_matrix_sweep_space_evidence(
        sweep_evidence(hyperparameters=hyper, sampled_configurations=configs, winning_configuration_id="a")
    )
    assert "configuration_hyperparameter_not_in_choices" in codes(result)


# --- scalar field -------------------------------------------------------------


def field_evidence(*claims: dict[str, object], **overrides: object) -> dict[str, object]:
    evidence: dict[str, object] = {
        "schema": mr.MATRIX_SCALAR_FIELD_SCHEMA,
        "target_suite": mr.APPENDIX_A_TARGET_SUITE,
        "target_id": "mm_4x4x4",
        "evidence_status": "verified_offline",
        "source_refs": [{"source": "arXiv:2506.13131v1", "page": 34, "claim": "complex-valued row"}],
        "field_claims": list(claims),
    }
    evidence.update(overrides)
    return evidence


def complex_claim(**overrides: object) -> dict[str, object]:
    claim: dict[str, object] = {
        "claim_id": "complex",
        "scalar_field": "complex",
        "certification_field": "C",
        "characteristic": "zero",
        "applicability": ["complex_matrices", "real_matrices"],
        "certificate_scope": "complex_and_real",
        "coefficient_representation": "complex_half_integer",
        "algorithm_ref": "algorithm.json",
        "certificate_ref": "certificate.json",
    }
    claim.update(overrides)
    return claim


def finite_claim(**overrides: object) -> dict[str, object]:
    claim: dict[str, object] = {
        "claim_id": "f2",
        "scalar_field": "finite_field",
        "certification_field": "F2",
        "characteristic": "positive",
        "prime_characteristic": 2,
        "field_order": 2,
        "applicability": ["finite_field_matrices"],
        "certificate_scope": "finite_field_only",
        "coefficient_representation": "finite_field",
        "algorithm_ref": "a",
        "certificate_ref": "c",
    }
    claim.update(overrides)
    return claim


def integer_claim(**overrides: object) -> dict[str, object]:
    claim: dict[str, object] = {
        "claim_id": "z",
        "scalar_field": "any_field",
        "certification_field": "Z",
        "characteristic": "any",
        "applicability": ["all_fields"],
        "certificate_scope": "all_fields",
        "coefficient_representation": "integer",
        "algorithm_ref": "a",
        "certificate_ref": "c",
    }
    claim.update(overrides)
    return claim


def test_scalar_field_claims_validate() -> None:
    result = mr.validate_matrix_scalar_field_evidence(field_evidence(complex_claim(), finite_claim(), integer_claim()))
    assert result.ok, result.issues
    assert (result.field_claim_count, result.complex_claim_count) == (3, 1)


@pytest.mark.parametrize(
    "claim, code",
    [
        (complex_claim(certification_field="Q"), "certification_field_mismatch"),
        (complex_claim(characteristic="positive"), "invalid_complex_characteristic"),
        (complex_claim(applicability=["complex_matrices"]), "missing_complex_real_applicability"),
        (complex_claim(coefficient_representation="integer"), "invalid_complex_coefficient_representation"),
        (finite_claim(certification_field="F3"), "invalid_prime_characteristic"),
        (finite_claim(certification_field="F4"), "invalid_certification_field"),
        (finite_claim(field_order=4), "unsupported_field_order"),
        (finite_claim(certificate_scope="all_fields"), "invalid_finite_field_certificate_scope"),
        (integer_claim(coefficient_representation="half_integer"), "any_field_requires_integer_coefficients"),
        (integer_claim(certification_field="Q"), "certification_field_mismatch"),
        (integer_claim(certificate_ref=""), "missing_certificate_ref"),
        (integer_claim(scalar_field="quaternion"), "invalid_scalar_field"),
        (integer_claim(applicability=["everything"]), "invalid_applicability"),
    ],
)
def test_scalar_field_rejections(claim: dict[str, object], code: str) -> None:
    result = mr.validate_matrix_scalar_field_evidence(field_evidence(claim))
    assert not result.ok
    assert code in codes(result)


def test_scalar_field_complex_claim_needs_complex_audit_target() -> None:
    result = mr.validate_matrix_scalar_field_evidence(field_evidence(complex_claim(), target_id="mm_2x2x2"))
    assert "target_not_paper_complex_valued" in codes(result)
    duplicate = mr.validate_matrix_scalar_field_evidence(field_evidence(integer_claim(), integer_claim()))
    assert "duplicate_field_claim_id" in codes(duplicate)


def test_scalar_field_contract_only_needs_no_refs() -> None:
    claim = integer_claim(algorithm_ref=None, certificate_ref=None)
    assert mr.validate_matrix_scalar_field_evidence(field_evidence(claim, evidence_status="contract_only")).ok
    assert not mr.validate_matrix_scalar_field_evidence(field_evidence(claim)).ok


def test_validators_reject_non_objects() -> None:
    for validator in (
        mr.validate_matrix_result_report,
        mr.validate_matrix_near_integrality_evidence,
        mr.validate_matrix_sweep_space_evidence,
        mr.validate_matrix_scalar_field_evidence,
    ):
        result = validator(["not", "an", "object"])
        assert not result.ok and codes(result) == {"invalid_shape"}


def test_module_imports_no_search_or_llm_code() -> None:
    code = (
        "import sys\n"
        "import libreevolve.problems.benchmarks.matrix_results\n"
        "import libreevolve.problems.benchmarks.matrix_exhibits\n"
        "bad = [n for n in sys.modules if n.startswith(('libreevolve.llm', 'libreevolve.core'))]\n"
        "print(bad)\n"
    )
    out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=True)
    assert out.stdout.strip() == "[]"
