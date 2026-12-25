"""Offline tests for benchmark hardening: pins, leakage and replay (#263)."""

from __future__ import annotations

import json

import pytest

from libreevolve.problems.benchmarks.benchmark_hardening import (
    HARDENING_CHECKS,
    HARDENING_ISSUE_CODES,
    check_heldout_isolation,
    check_replay,
    harden_run,
    heldout_fingerprint,
)
from libreevolve.problems.benchmarks.benchmark_run_contract import parse_run_record
from tests import _benchmark_evidence_fixtures as fx


@pytest.fixture(scope="module")
def verification():
    return fx.sorting_verification()


@pytest.fixture
def run(tmp_path, verification):
    return fx.build_sorting_run(tmp_path / "a", verification[1])


def _harden(run, **kwargs):
    defaults = dict(
        artifact_root=run.artifact_root,
        verifier_root=run.verifier_root,
        input_root=run.input_root,
        replay_record=run.run_record,
    )
    defaults.update(kwargs)
    return harden_run(run.contract, run.run_record, **defaults)


def _codes(report) -> set[str]:
    return {item.code for item in report.issues}


def test_clean_run_with_fresh_replay_is_hardened(tmp_path, run):
    # The replay is an independent second verification of the same candidate.
    _, fresh = fx.sorting_verification()
    replay = fx.build_sorting_run(tmp_path / "b", fresh)
    report = _harden(run, replay_record=replay.run_record)
    assert report.hardened, report.issues
    record = report.to_record()
    assert [item["check"] for item in record["checks"]] == list(HARDENING_CHECKS)
    assert all(item["status"] == "passed" for item in record["checks"])


def test_report_json_is_byte_identical_across_runs(tmp_path, verification, run):
    other = fx.build_sorting_run(tmp_path / "b", verification[1])
    first = _harden(run).to_json()
    assert first == _harden(run).to_json()
    assert first == _harden(other).to_json()
    assert first.encode("utf-8") == _harden(other).to_json().encode("utf-8")
    assert json.loads(first)["hardened"] is True


def test_unrun_checks_are_never_reported_as_passed(run):
    report = _harden(run, verifier_root=None, input_root=None, replay_record=None)
    statuses = dict(report.checks)
    assert statuses["verifier_pin"] == statuses["input_pins"] == statuses["replay"] == "not_run"
    assert not report.hardened and not report.issues


def test_tampered_verifier_fails_the_pin(run):
    verifier = run.verifier_root / "verify.py"
    verifier.write_text(verifier.read_text(encoding="utf-8") + "\n# edited\n", encoding="utf-8")
    report = _harden(run)
    assert _codes(report) == {"verifier_pin_mismatch"}
    assert dict(report.checks)["verifier_pin"] == "failed"


def test_missing_verifier_bundle_is_unreadable(run, tmp_path):
    report = _harden(run, verifier_root=tmp_path / "nowhere")
    assert _codes(report) == {"verifier_bundle_unreadable"}


def test_tampered_or_missing_inputs_fail(run):
    (run.input_root / "config.yaml").write_text("max_iterations: 300\n", encoding="utf-8")
    (run.input_root / "task_description.txt").unlink()
    assert _codes(_harden(run)) == {"input_tampered", "input_missing"}


def test_run_contract_violations_surface(run):
    record = dict(run.run_record, seed_results=run.run_record["seed_results"][:1])
    report = harden_run(
        run.contract, record, artifact_root=run.artifact_root,
        verifier_root=run.verifier_root, input_root=run.input_root, replay_record=record,
    )
    assert "run_contract_violation" in _codes(report)
    assert any("seed_missing" in item.subject for item in report.issues)


def test_heldout_case_leaked_into_jsonl_prompt_is_caught(run):
    prompts = run.artifact_root / "prompts.jsonl"
    prompts.write_text(
        prompts.read_text(encoding="utf-8")
        + json.dumps({"role": "user", "examples": [[3, 1, 2], fx.HELDOUT_CASE]}) + "\n",
        encoding="utf-8",
    )
    issues = check_heldout_isolation(run.artifact_root, ["prompts.jsonl"], run.contract.heldout_digests)
    assert [(item.code, item.subject) for item in issues] == [("heldout_leak", "prompts.jsonl")]


def test_heldout_case_leaked_as_text_line_is_caught(tmp_path):
    (tmp_path / "notes.txt").write_text("context\r\n  secret case  \r\n", encoding="utf-8")
    issues = check_heldout_isolation(tmp_path, ["notes.txt"], [heldout_fingerprint("secret case")])
    assert [item.code for item in issues] == ["heldout_leak"]
    assert check_heldout_isolation(tmp_path, ["notes.txt"], [heldout_fingerprint("other")]) == ()


def test_leak_in_recorded_artifact_fails_hardening(run):
    (run.artifact_root / "results.json").write_text(json.dumps({"leak": fx.HELDOUT_CASE}), encoding="utf-8")
    codes = _codes(_harden(run))
    assert "heldout_leak" in codes and "run_contract_violation" in codes


def test_replay_drift_is_reported_per_seed(run):
    first, _ = parse_run_record(run.run_record)
    assert first is not None
    drift = json.loads(json.dumps(run.run_record))
    drift["seed_results"][1]["score"] = "0.500000"
    drift["seed_results"][2]["receipt_digest"] = "f" * 64
    drift["seed_results"][2]["accepted"] = False
    issues = check_replay(first, drift)
    assert {(item.code, item.subject) for item in issues} == {
        ("replay_score_mismatch", "seed:1"),
        ("replay_receipt_mismatch", "seed:2"),
        ("replay_acceptance_mismatch", "seed:2"),
    }
    fewer = dict(run.run_record, seed_results=run.run_record["seed_results"][:2])
    assert [item.code for item in check_replay(first, fewer)] == ["replay_seed_set_mismatch"]
    assert [item.code for item in check_replay(first, {"schema": "x"})] == ["replay_record_invalid"]
    other_contract = dict(run.run_record, contract_digest="e" * 64)
    assert [item.code for item in check_replay(first, other_contract)] == ["replay_contract_mismatch"]


def test_issue_codes_are_closed(run):
    (run.input_root / "config.yaml").unlink()
    report = _harden(run)
    assert _codes(report) <= HARDENING_ISSUE_CODES
