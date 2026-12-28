"""Offline evidence-binding and refusal tests for the source comparison."""
from dataclasses import replace

import pytest

from libreevolve.problems.benchmarks._evidence import record_digest
from libreevolve.problems.benchmarks.claim_matrix import build_claim_row
from libreevolve.problems.benchmarks.scientific_report import (
    ArmRunRecord, ComparisonSpec, ComputeBudget, ComputeUsage,
)
from tests import _benchmark_evidence_fixtures as fx


def inputs(tmp_path):
    claim = fx.strassen_claim(tmp_path, with_certificate=False)
    budget = ComputeBudget(evaluations=10)
    runs = [ArmRunRecord(
        arm=arm, seed=seed, model_id="fixture", request_parameters_sha256="a" * 64,
        evaluator_id="matrix:2x2x2", evaluator_version="1", evaluator_config_sha256="b" * 64,
        heldout_split_sha256="c" * 64, metric="rank", metric_direction="minimize",
        score=7, compute_budget=budget, compute_usage=ComputeUsage(evaluations=10),
    ) for arm in ("baseline", "local") for seed in (1, 2)]
    claim["local_run_digest"] = record_digest(runs[2].to_record())
    source = {"version": "paper-v1", "locator": "table 1", "task": "matrix:2x2x2",
              "objective": "rank", "direction": "minimize", "value": "7",
              "comparison": "exact"}
    spec = ComparisonSpec(baseline_arm="baseline", treatment_arm="local", min_replicates=2)
    return source, claim, runs, spec


def test_verified_exact_witness_and_determinism(tmp_path):
    source, claim, runs, spec = inputs(tmp_path)
    row = build_claim_row(source, claim, tmp_path, runs, spec)
    assert row["status"] == "reproduced"
    assert row["source"] == source
    assert row["local"]["claim_id"] == claim["claim_id"]
    assert row["reasons"] == []
    assert row == build_claim_row(source, claim, tmp_path, list(reversed(runs)), spec)


def test_modified_artifact_blocks(tmp_path):
    source, claim, runs, spec = inputs(tmp_path)
    path = tmp_path / "strassen" / "algorithm.json"
    path.write_bytes(path.read_bytes() + b" ")
    row = build_claim_row(source, claim, tmp_path, runs, spec)
    assert row["status"] == "blocked"
    assert "certification:artifact_digest_mismatch" in row["reasons"]


def test_swapped_identity_and_task_block(tmp_path):
    source, claim, runs, spec = inputs(tmp_path)
    claim["local_run_digest"] = record_digest(runs[0].to_record())
    assert "local_run_not_found" in build_claim_row(source, claim, tmp_path, runs, spec)["reasons"]
    claim["local_run_digest"] = record_digest(runs[2].to_record())
    source["task"] = "matrix:3x3x3"
    assert "task_mismatch" in build_claim_row(source, claim, tmp_path, runs, spec)["reasons"]


def test_other_result_cannot_borrow_certificate(tmp_path):
    source, claim, runs, spec = inputs(tmp_path)
    runs[2] = replace(runs[2], score=8)
    claim["local_run_digest"] = record_digest(runs[2].to_record())
    assert "local_value_mismatch" in build_claim_row(source, claim, tmp_path, runs, spec)["reasons"]


def test_budget_and_absent_comparator_block(tmp_path):
    source, claim, runs, spec = inputs(tmp_path)
    runs[0] = replace(runs[0], compute_budget=ComputeBudget(evaluations=20))
    row = build_claim_row(source, claim, tmp_path, runs, spec)
    assert "fairness:compute_budget_mismatch" in row["reasons"]
    row = build_claim_row(source, claim, tmp_path, runs[2:], spec)
    assert "fairness:empty_arm" in row["reasons"]
    assert row["status"] == "blocked"


def test_verified_different_score_and_incomparable_metric_block(tmp_path):
    source, claim, runs, spec = inputs(tmp_path)
    source["value"] = "6"
    row = build_claim_row(source, claim, tmp_path, runs, spec)
    assert row["local"]["certified"] is True
    assert "value_disagreement" in row["reasons"]
    source["objective"] = "cost"
    assert "metric_mismatch" in build_claim_row(source, claim, tmp_path, runs, spec)["reasons"]


@pytest.mark.parametrize("field,value", [("comparison", "approximately"), ("version", ""), ("value", "NaN")])
def test_invalid_source_blocks(tmp_path, field, value):
    source, claim, runs, spec = inputs(tmp_path)
    source[field] = value
    assert build_claim_row(source, claim, tmp_path, runs, spec)["status"] == "blocked"


def test_run_digest_must_match_and_comparison_does_not_mutate(tmp_path):
    import copy

    source, claim, runs, spec = inputs(tmp_path)
    original = copy.deepcopy((source, claim, runs))
    claim["local_run_digest"] = "d" * 64
    row = build_claim_row(source, claim, tmp_path, runs, spec)
    assert row["status"] == "blocked" and "local_run_not_found" in row["reasons"]
    claim["local_run_digest"] = original[1]["local_run_digest"]
    build_claim_row(source, claim, tmp_path, runs, spec)
    assert (source, claim, runs) == original


def test_run_task_and_direction_must_match_claim(tmp_path):
    source, claim, runs, spec = inputs(tmp_path)
    runs[2] = replace(runs[2], evaluator_id="matrix:3x3x3", metric_direction="maximize")
    claim["local_run_digest"] = record_digest(runs[2].to_record())
    row = build_claim_row(source, claim, tmp_path, runs, spec)
    assert {"task_mismatch", "metric_mismatch"} <= set(row["reasons"])


def test_budget_overrun_blocks(tmp_path):
    source, claim, runs, spec = inputs(tmp_path)
    runs[2] = replace(runs[2], compute_usage=ComputeUsage(evaluations=11))
    claim["local_run_digest"] = record_digest(runs[2].to_record())
    assert "fairness:budget_overrun" in build_claim_row(source, claim, tmp_path, runs, spec)["reasons"]
