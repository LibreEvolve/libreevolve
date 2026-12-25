"""evolve() wiring of the candidate status policy (#325).

Fictional problem, scripted fake LLM and the real local validator. No model
requests are made.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from libreevolve.core.evolve_resume import EvolveResumeError, load_evolve_resume_bundle
from libreevolve.population.candidate_status import (
    CANDIDATE_STATUS_RUNTIME_SCHEMA,
    CandidateStatusError,
    CandidateStatusLedger,
    CandidateStatusPolicy,
    compare_replayed_ledger,
)
from tests.core.test_evolve_resume import _config, _generated_trace, _interrupted, _run
from tests.core.test_loop import _rows, _runtime

POLICY = {
    "invalid_program_retention": "diagnostic",
    "sampling_eligibility_scope": "cell_occupants",
}


def _statuses(record: dict) -> dict[str, dict]:
    return {status["program_id"]: status for status in record["ledger"]["statuses"]}


def test_default_policy_adds_no_runtime_or_resume_records(tmp_path):
    _best, run_dir = _run(tmp_path, _config(tmp_path, "plain", max_generations=2))
    assert "candidate_status" not in _runtime(run_dir)

    _config_, source_dir = _interrupted(tmp_path, "plain-source")
    bundle = load_evolve_resume_bundle(source_dir)
    assert bundle.candidate_status_ledger is None
    _best, resumed_dir = _run(
        tmp_path,
        _config(tmp_path, "plain-resumed", max_generations=4),
        offset=bundle.start_step,
        resume_from=bundle,
    )
    runtime = _runtime(resumed_dir)
    assert "candidate_status" not in runtime
    assert "candidate_status_replay" not in runtime["evolve_resume"]


def test_declared_policy_records_a_restorable_ledger_for_every_admission(tmp_path):
    config = _config(tmp_path, "declared", max_generations=4, **POLICY)
    _best, run_dir = _run(tmp_path, config)
    record = _runtime(run_dir)["candidate_status"]
    assert record["schema"] == CANDIDATE_STATUS_RUNTIME_SCHEMA
    policy = CandidateStatusPolicy.from_config(config)
    assert record["policy"] == policy.to_record()
    ledger = CandidateStatusLedger.restore(record["ledger"], policy)
    assert ledger.counts() == record["counts"]

    history_ids = {row["id"] for row in _rows(run_dir, "history.jsonl")}
    statuses = _statuses(record)
    assert set(statuses) == history_ids
    invalid = {pid for pid, s in statuses.items() if not s["validity"]["valid"]}
    assert invalid, "the scripted responses include an invalid candidate"
    assert set(record["diagnostic_program_ids"]) == invalid
    for program_id in invalid:
        assert statuses[program_id]["retention"]["reason"] == "diagnostic_invalid"
        assert statuses[program_id]["sampling_eligibility"]["eligible"] is False


def test_resume_replays_and_verifies_the_source_ledger(tmp_path):
    reference_config = _config(tmp_path, "reference", max_generations=4, **POLICY)
    _best, reference_dir = _run(tmp_path, reference_config)
    _source_config, source_dir = _interrupted(tmp_path, "source", **POLICY)
    source_record = _runtime(source_dir)["candidate_status"]

    bundle = load_evolve_resume_bundle(source_dir)
    assert bundle.candidate_status_ledger == source_record["ledger"]
    _best, resumed_dir = _run(
        tmp_path,
        _config(tmp_path, "resumed", max_generations=4, **POLICY),
        offset=bundle.start_step,
        resume_from=bundle,
        controller_checkpoint=True,
    )
    runtime = _runtime(resumed_dir)
    replay = runtime["evolve_resume"]["candidate_status_replay"]
    restored = len(bundle.entries)
    assert replay["verified"] == restored > 0
    assert replay["mismatched"] == 0
    assert replay["verified"] + replay["not_replayed"] == len(source_record["ledger"]["statuses"])
    # The resumed run ends with the same statuses as the uninterrupted run.
    assert _generated_trace(resumed_dir) == _generated_trace(reference_dir)
    assert runtime["candidate_status"]["ledger"] == _runtime(reference_dir)[
        "candidate_status"
    ]["ledger"]


def test_resume_refuses_a_source_ledger_the_replay_contradicts(tmp_path):
    _source_config, source_dir = _interrupted(tmp_path, "tampered", **POLICY)
    manifest_path = source_dir / "manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    statuses = manifest["runtime"]["candidate_status"]["ledger"]["statuses"]
    valid = next(s for s in statuses if s["validity"]["valid"] and s["retention"]["retained"])
    valid["retention"] = {"retained": False, "reason": "archive_rejected"}
    valid["sampling_eligibility"] = {"eligible": False, "reason": "not_retained"}
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")

    bundle = load_evolve_resume_bundle(source_dir)
    with pytest.raises(EvolveResumeError) as caught:
        _run(
            tmp_path,
            _config(tmp_path, "tampered-resumed", max_generations=4, **POLICY),
            offset=bundle.start_step,
            resume_from=bundle,
        )
    assert caught.value.code == "candidate_status_mismatch"
    assert valid["program_id"] in str(caught.value)


def test_bundle_rejects_a_malformed_source_ledger(tmp_path):
    _source_config, source_dir = _interrupted(tmp_path, "malformed", **POLICY)
    manifest_path = source_dir / "manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    manifest["runtime"]["candidate_status"]["ledger"]["statuses"][0]["note"] = "x"
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
    with pytest.raises(EvolveResumeError) as caught:
        load_evolve_resume_bundle(source_dir)
    assert caught.value.code == "candidate_status_unreadable"


def _ledger(policy, *statuses):
    from libreevolve.population.candidate_status import CandidateStatus

    ledger = CandidateStatusLedger(policy)
    for program_id, retained in statuses:
        ledger.record(
            CandidateStatus(
                program_id=program_id,
                valid=True,
                validity_reason="valid",
                retained=retained,
                retention_reason="archive_cell" if retained else "archive_rejected",
                sampling_eligible=retained,
                eligibility_reason="archive_retained" if retained else "not_retained",
                admission_reason="empty_cell" if retained else "not_improving_cell",
            )
        )
    return ledger


def test_compare_replayed_ledger_counts_and_refuses_disagreement():
    policy = CandidateStatusPolicy()
    source = _ledger(policy, ("a", True), ("b", False), ("c", True))
    replayed = _ledger(policy, ("a", True), ("b", False), ("d", True))
    assert compare_replayed_ledger(source, replayed) == {
        "verified": 2,
        "not_replayed": 1,
        "unverified": 1,
        "mismatched": 0,
    }
    with pytest.raises(CandidateStatusError, match="'b'"):
        compare_replayed_ledger(source, _ledger(policy, ("a", True), ("b", True)))
    other = CandidateStatusPolicy(sampling_eligibility_scope="cell_occupants")
    with pytest.raises(CandidateStatusError, match="policy"):
        compare_replayed_ledger(source, _ledger(other, ("a", True)))
