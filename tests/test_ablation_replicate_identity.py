"""Identity checks for multi-seed ablation results."""
from __future__ import annotations

import copy

import pytest

from libreevolve.problems.benchmarks import ablation_results as res
from libreevolve.tools import ablation_runner as ar
from tests import _ablation_fixtures as fx

MATRIX = "matrix_tensor_decomposition"
KISSING = "kissing_number_sphere_packing"


def _record(report=None, target="target"):
    return res.build_ablation_results([
        res.ResultSource(target, MATRIX, report if report is not None else fx.runner_report())
    ])


def _codes(record):
    return {problem.code for problem in res.validate_ablation_results(record).issues}


@pytest.mark.parametrize("seeds", [[1, 1, 2], [True, 2, 3], [1.0, 2, 3]])
def test_builder_requires_distinct_integer_source_seeds(seeds):
    report = fx.runner_report()
    report["budget_verification"]["seeds"] = seeds
    with pytest.raises(res.AblationResultsError, match="malformed budget_verification"):
        _record(report)


def test_builder_reports_unhashable_target_as_typed_error():
    with pytest.raises(res.AblationResultsError, match="target_id must be a string"):
        res.build_ablation_results([res.ResultSource([], MATRIX, fx.runner_report())])


@pytest.mark.parametrize("seed", [True, 1.0, 99])
def test_receipts_with_boolean_float_or_undeclared_seeds_stay_visible_and_unscored(seed):
    report = fx.runner_report()
    report["runs"][0]["seed"] = seed
    record = _record(report)
    receipt = record["runs"][0]
    assert receipt["status"] == ar.STATUS_INVALID
    assert receipt["invalid_reason"] == res.REASON_RECEIPT_UNEXPECTED
    assert receipt["best_public_score"] is None
    assert not any(row["target_id"] == "target" and row["variant_id"] == receipt["variant_id"]
                   and type(row["seed"]) is int and row["seed"] == seed for row in record["records"])
    assert res.validate_ablation_results(record).ok


def test_duplicate_completed_receipt_identities_are_invalid_and_unscored():
    report = fx.runner_report()
    duplicate = copy.deepcopy(report["runs"][0])
    report["runs"].append(duplicate)
    record = _record(report)
    matches = [run for run in record["runs"] if run["runner_arm"] == duplicate["arm"]
               and type(run["seed"]) is int and run["seed"] == duplicate["seed"]]
    assert len(matches) == 2
    assert all(run["status"] == ar.STATUS_INVALID for run in matches)
    assert all(run["invalid_reason"] == res.REASON_RECEIPT_UNEXPECTED for run in matches)
    assert not any(row["variant_id"] == matches[0]["variant_id"] and row["seed"] == matches[0]["seed"]
                   for row in record["records"])
    assert res.validate_ablation_results(record).ok


def test_saved_validation_checks_declared_seed_and_duplicate_completed_identity():
    record = _record()
    completed = next(run for run in record["runs"] if run["status"] == ar.STATUS_COMPLETED)
    record["runs"].append(copy.deepcopy(completed))
    record["records"].append(copy.deepcopy(record["records"][0]))
    codes = _codes(record)
    assert "duplicate_completed_run" in codes
    assert "duplicate_record" in codes

    clean = _record()
    first = next(run for run in clean["runs"] if run["status"] == ar.STATUS_COMPLETED)
    first["seed"] = True
    assert "invalid_run_seed" in _codes(clean)


@pytest.mark.parametrize("where", ["run_variant", "run_seed", "row_variant", "row_seed", "row_fraction"])
def test_unhashable_saved_identity_values_return_validation_issues(where):
    record = _record()
    if where.startswith("run_"):
        run = next(item for item in record["runs"] if item["status"] == ar.STATUS_COMPLETED)
        run["variant_id" if where == "run_variant" else "seed"] = []
    else:
        row = record["records"][0]
        field = {"row_variant": "variant_id", "row_seed": "seed", "row_fraction": "budget_fraction"}[where]
        row[field] = []
    validation = res.validate_ablation_results(record)
    assert not validation.ok
    assert validation.issues


def test_unhashable_saved_evidence_label_returns_validation_issue():
    record = _record()
    record["sources"][0]["offline_fixture"] = []
    validation = res.validate_ablation_results(record)
    assert not validation.ok
    assert "mixed_evidence_sources" in {problem.code for problem in validation.issues}


def test_legitimate_seed_reuse_across_targets_and_variants_is_allowed():
    record = res.build_ablation_results([
        res.ResultSource("matrix", MATRIX, fx.runner_report()),
        res.ResultSource("kissing", KISSING, fx.runner_report()),
    ])
    assert res.validate_ablation_results(record).ok
    assert any(row["seed"] == 1 and row["target_id"] == "matrix" for row in record["records"])
    assert any(row["seed"] == 1 and row["target_id"] == "kissing" for row in record["records"])
    assert len({row["variant_id"] for row in record["records"] if row["seed"] == 1}) > 1
