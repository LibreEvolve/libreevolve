"""Validity, archive retention and sampling eligibility (#325)."""

from __future__ import annotations

import pytest

from tests.population.archive_admission_scenario import (
    SCENARIO_VARIANTS,
    canonical_floats,
    canonical_sha256,
    load_golden,
    redact_digests,
    run_scenario,
)

# canonical_sha256 of each unredacted, float-canonicalized scenario result on
# origin/main c87e7b62, before the separation. It pins the RNG-state digests
# that the golden JSON file shows as placeholders. Re-pinned for #654: the
# diversity descriptor (and the novelty_descriptor copied from it) now sits on
# the 1e-9 quantization grid; ids, cells, admissions and every sampling
# decision are byte-identical to the previous pin.
GOLDEN_SHA256 = {
    "default": "bd8b1b83b1a6f1fc317ca2ae6489c3938df7b0de14d9480229bce3b1928b55c3",  # pragma: allowlist secret
    "single_island": "ff649331eb36dd505cf5d5174c7ba55c4c40147d717db46476be5527ba029353",  # pragma: allowlist secret
}


@pytest.mark.parametrize("variant", sorted(SCENARIO_VARIANTS))
def test_default_policy_reproduces_golden_admission_and_sampling(tmp_path, variant):
    _, observed = run_scenario(tmp_path, **SCENARIO_VARIANTS[variant])
    golden = load_golden()[variant]
    redacted = redact_digests(observed)
    assert redacted["admissions"] == golden["admissions"]
    assert redacted["archive_state"] == golden["archive_state"]
    assert redacted["parents"] == golden["parents"]
    assert redacted["inspirations"] == golden["inspirations"]
    assert redacted == golden
    assert canonical_sha256(observed) == GOLDEN_SHA256[variant]

def test_golden_canonicalization_absorbs_one_ulp_platform_drift():
    # macOS arm64 and Linux x86-64 disagreed in the last bit of this
    # diversity descriptor; both must canonicalize to the same golden value.
    linux, macos = 0.18487864383638852, 0.18487864383638863
    assert linux != macos
    assert canonical_floats({"diversity": linux}) == canonical_floats({"diversity": macos})
    assert canonical_sha256(canonical_floats([linux])) == canonical_sha256(
        canonical_floats([macos])
    )


# --- separated statuses -----------------------------------------------------

import json
import random
from dataclasses import replace

from libreevolve.core.config import Config, ConfigError
from libreevolve.core.database import ProgramDatabase, replay_sampling_decision
from libreevolve.population.candidate_status import (
    CANDIDATE_STATUS_SCHEMA,
    CandidateStatus,
    CandidateStatusError,
    CandidateStatusLedger,
    CandidateStatusPolicy,
    classify_admission,
    sampling_exclusions,
)
from tests.population.archive_admission_scenario import (
    build_database,
    objective_schema,
    scenario_programs,
)

SINGLE_ISLAND = SCENARIO_VARIANTS["single_island"]
CELL_OCCUPANTS = {**SINGLE_ISLAND, "sampling_eligibility_scope": "cell_occupants"}
DIAGNOSTIC = {**SINGLE_ISLAND, "invalid_program_retention": "diagnostic"}

INVALID_IDS = {"p04", "p05"}
NOT_IMPROVING_ID = "p09"
ELITE_ONLY_ID = "p11"


def _status_triplet(status: CandidateStatus) -> tuple:
    return (
        (status.valid, status.validity_reason),
        (status.retained, status.retention_reason),
        (status.sampling_eligible, status.eligibility_reason),
        status.admission_reason,
    )


def _decision_ids(db: ProgramDatabase) -> set[str]:
    ids: set[str] = set()
    for decision in db.sampling_decisions():
        ids.update(decision["candidate_pool_ids"])
        ids.update(decision["selected_program_ids"])
    return ids


def test_default_policy_classifies_every_outcome_family(tmp_path):
    db, _ = run_scenario(tmp_path, **SINGLE_ISLAND)
    statuses = {status.program_id: status for status in db.candidate_statuses()}
    assert list(statuses) == [program.id for program in scenario_programs()]
    assert _status_triplet(statuses["p04"]) == (
        (False, "invalid_evaluation"),
        (False, "history_only_invalid"),
        (False, "invalid"),
        "invalid_evaluation",
    )
    assert _status_triplet(statuses["p05"]) == (
        (False, "non_finite_fitness"),
        (False, "history_only_invalid"),
        (False, "invalid"),
        "non_finite_fitness",
    )
    assert _status_triplet(statuses["p06"]) == (
        (True, "valid"),
        (False, "below_threshold"),
        (False, "not_retained"),
        "below_threshold",
    )
    assert _status_triplet(statuses[NOT_IMPROVING_ID]) == (
        (True, "valid"),
        (False, "archive_rejected"),
        (False, "not_retained"),
        "not_improving_cell",
    )
    assert _status_triplet(statuses[ELITE_ONLY_ID]) == (
        (True, "valid"),
        (True, "archive_elite"),
        (True, "archive_retained"),
        "elite_only",
    )
    assert _status_triplet(statuses["p08"]) == (
        (True, "valid"),
        (True, "archive_cell"),
        (True, "archive_retained"),
        "cell_replaced",
    )
    assert db.sampling_ineligible_ids() == frozenset()
    assert db.diagnostic_programs() == []
    assert db.candidate_status_counts()["validity"] == {
        "valid": 10,
        "invalid_evaluation": 1,
        "non_finite_fitness": 1,
    }


@pytest.mark.parametrize("overrides", [SINGLE_ISLAND, CELL_OCCUPANTS, DIAGNOSTIC])
def test_not_improving_and_invalid_candidates_never_reach_sampling(tmp_path, overrides):
    db, observed = run_scenario(tmp_path, **overrides)
    rejected = next(e for e in observed["admissions"] if e["program_id"] == NOT_IMPROVING_ID)
    assert rejected["admitted"] is False
    assert rejected["reason"] == "not_improving_cell"
    assert rejected["sampling_eligible"] is False
    sampled = _decision_ids(db)
    assert NOT_IMPROVING_ID not in sampled
    assert not (INVALID_IDS & sampled)
    retained = {p.id for p in db._islands._retained_programs()}
    assert NOT_IMPROVING_ID not in retained
    assert not (INVALID_IDS & retained)
    # The rejected candidate is still part of the run's history and lineage.
    assert NOT_IMPROVING_ID in observed["all_program_ids"]


def test_cell_occupant_scope_keeps_secondary_archive_programs_retained_but_unsampled(tmp_path):
    db, observed = run_scenario(tmp_path, **CELL_OCCUPANTS)
    status = db.candidate_status(ELITE_ONLY_ID)
    assert _status_triplet(status) == (
        (True, "valid"),
        (True, "archive_elite"),
        (False, "secondary_archive_only"),
        "elite_only",
    )
    assert ELITE_ONLY_ID in db.sampling_ineligible_ids()
    assert ELITE_ONLY_ID in {p.id for p in db._islands._retained_programs()}
    assert ELITE_ONLY_ID not in _decision_ids(db)
    for decision in db.sampling_decisions():
        assert ELITE_ONLY_ID in decision["sampling_ineligible_program_ids"]
    # Retained-but-ineligible programs stay in lineage and every export.
    assert ELITE_ONLY_ID in observed["all_program_ids"]
    assert ELITE_ONLY_ID in json.dumps(observed["archive_state"])
    history = (tmp_path / "archive_admission_golden" / "history.jsonl").read_text(
        encoding="utf-8"
    )
    records = [json.loads(line) for line in history.splitlines() if line.strip()]
    elite_only = next(record for record in records if record["id"] == ELITE_ONLY_ID)
    assert elite_only["parent_id"] == "p03"
    assert ELITE_ONLY_ID in db.workspace_retention_roots().elite_ids
    # The policy changes who is sampled, never what the archive retains.
    _, default = run_scenario(tmp_path / "default", **SINGLE_ISLAND)
    assert observed["admissions"] == default["admissions"]
    assert observed["archive_state"] == default["archive_state"]


def test_cell_occupant_scope_decisions_replay(tmp_path):
    db, _ = run_scenario(tmp_path, **CELL_OCCUPANTS)
    rng = random.Random(20261224)
    for decision in db.sampling_decisions():
        assert replay_sampling_decision(decision, rng) == decision["selected_program_ids"]


def test_diagnostic_retention_keeps_invalid_programs_for_lineage_only(tmp_path):
    db, observed = run_scenario(tmp_path, **DIAGNOSTIC)
    assert {p.id for p in db.diagnostic_programs()} == INVALID_IDS
    for program_id in INVALID_IDS:
        status = db.candidate_status(program_id)
        assert status.retained is True
        assert status.retention_reason == "diagnostic_invalid"
        assert status.sampling_eligible is False
        assert status.eligibility_reason == "invalid"
    assert INVALID_IDS <= db.workspace_retention_roots().elite_ids
    assert not (INVALID_IDS & _decision_ids(db))
    _, default = run_scenario(tmp_path / "default", **SINGLE_ISLAND)
    assert observed["admissions"] == default["admissions"]
    assert observed["archive_state"] == default["archive_state"]
    assert observed["parents"] == default["parents"]
    assert observed["inspirations"] == default["inspirations"]


def test_history_only_retention_does_not_pin_invalid_workspaces(tmp_path):
    db, _ = run_scenario(tmp_path, **SINGLE_ISLAND)
    assert not (INVALID_IDS & db.workspace_retention_roots().elite_ids)


@pytest.mark.parametrize("overrides", [SINGLE_ISLAND, CELL_OCCUPANTS, DIAGNOSTIC])
def test_candidate_status_snapshot_round_trips(tmp_path, overrides):
    db, _ = run_scenario(tmp_path / "live", **overrides)
    snapshot = db.candidate_status_snapshot()
    programs = {program.id: program for program in scenario_programs()}
    restored = ProgramDatabase(
        Config(log_dir=str(tmp_path / "restored"), problem_name="restored", **overrides),
        objective_schema=objective_schema(),
        rng=random.Random(1),
        candidate_status_snapshot=json.loads(json.dumps(snapshot)),
        archive_programs_by_id=programs,
    )
    assert restored.candidate_status_snapshot() == snapshot
    assert restored.candidate_statuses() == db.candidate_statuses()
    assert [p.id for p in restored.diagnostic_programs()] == [
        p.id for p in db.diagnostic_programs()
    ]


def test_candidate_status_snapshot_refuses_policy_mismatch(tmp_path):
    db, _ = run_scenario(tmp_path / "live", **CELL_OCCUPANTS)
    with pytest.raises(CandidateStatusError, match="written under policy"):
        ProgramDatabase(
            Config(log_dir=str(tmp_path / "restored"), problem_name="r", **SINGLE_ISLAND),
            objective_schema=objective_schema(),
            candidate_status_snapshot=db.candidate_status_snapshot(),
        )


def test_ledger_restore_rejects_tampered_records():
    policy = CandidateStatusPolicy()
    status = CandidateStatus(
        program_id="a",
        valid=True,
        validity_reason="valid",
        retained=True,
        retention_reason="archive_cell",
        sampling_eligible=True,
        eligibility_reason="archive_retained",
        admission_reason="empty_cell",
    )
    ledger = CandidateStatusLedger(policy)
    ledger.record(status)
    snapshot = ledger.snapshot()
    assert snapshot["statuses"][0]["schema"] == CANDIDATE_STATUS_SCHEMA

    invalid_but_eligible = json.loads(json.dumps(snapshot))
    invalid_but_eligible["statuses"][0]["validity"] = {
        "valid": False,
        "reason": "invalid_evaluation",
    }
    with pytest.raises(CandidateStatusError, match="never sampling-eligible"):
        CandidateStatusLedger.restore(invalid_but_eligible, policy)

    duplicate = json.loads(json.dumps(snapshot))
    duplicate["statuses"].append(duplicate["statuses"][0])
    with pytest.raises(CandidateStatusError, match="repeats program id"):
        CandidateStatusLedger.restore(duplicate, policy)

    extra_field = json.loads(json.dumps(snapshot))
    extra_field["statuses"][0]["note"] = "x"
    with pytest.raises(CandidateStatusError, match="unexpected=\\['note'\\]"):
        CandidateStatusLedger.restore(extra_field, policy)

    permissive = json.loads(json.dumps(snapshot))
    permissive["policy"]["invalid_programs_sampling_eligible"] = True
    with pytest.raises(CandidateStatusError, match="cannot make invalid"):
        CandidateStatusLedger.restore(permissive, policy)

    unknown_reason = json.loads(json.dumps(snapshot))
    unknown_reason["statuses"][0]["retention"]["reason"] = "kept"
    with pytest.raises(CandidateStatusError, match="retention_reason"):
        CandidateStatusLedger.restore(unknown_reason, policy)


def test_status_invariants_are_enforced_at_construction():
    base = CandidateStatus(
        program_id="a",
        valid=True,
        validity_reason="valid",
        retained=False,
        retention_reason="archive_rejected",
        sampling_eligible=False,
        eligibility_reason="not_retained",
        admission_reason="not_improving_cell",
    )
    with pytest.raises(CandidateStatusError, match="not retained cannot be"):
        replace(base, sampling_eligible=True, eligibility_reason="archive_retained")
    with pytest.raises(CandidateStatusError, match="retention and its reason"):
        replace(base, retained=True)
    with pytest.raises(CandidateStatusError, match="validity and its reason"):
        replace(base, valid=False)


@pytest.mark.parametrize(
    ("field", "value"),
    [("invalid_program_retention", "archive"), ("sampling_eligibility_scope", "all")],
)
def test_config_rejects_undeclared_policy_values(tmp_path, field, value):
    with pytest.raises(ConfigError, match=field):
        Config(log_dir=str(tmp_path), problem_name="t", **{field: value}).validate()


def test_policy_reads_config_and_records_fixed_invalid_invariant():
    config = Config(
        invalid_program_retention="diagnostic",
        sampling_eligibility_scope="cell_occupants",
    )
    policy = CandidateStatusPolicy.from_config(config)
    assert not policy.is_default
    assert CandidateStatusPolicy.from_record(policy.to_record()) == policy
    assert policy.to_record()["invalid_programs_sampling_eligible"] is False
    assert CandidateStatusPolicy.from_config(Config()).is_default


def test_exclusions_follow_the_live_archive():
    scope = CandidateStatusPolicy(sampling_eligibility_scope="cell_occupants")
    assert sampling_exclusions({"a", "b"}, {"a"}, scope) == frozenset({"b"})
    assert sampling_exclusions({"a", "b"}, {"a"}, CandidateStatusPolicy()) == frozenset()


def test_readmitted_invalid_id_keeps_latest_status(tmp_path):
    db = build_database(tmp_path, **DIAGNOSTIC)
    program = scenario_programs()[4]
    db.admit(program)
    assert db.candidate_status("p04").retention_reason == "diagnostic_invalid"
    program.evaluation = {"is_valid": True}
    program.fitness = -1.0
    db.admit(program)
    assert db.candidate_status("p04").retention_reason == "below_threshold"
    assert db.diagnostic_programs() == []
    assert [s.program_id for s in db.candidate_statuses()] == ["p04"]


def test_classify_admission_does_not_mutate_the_event():
    event = {
        "program_id": "a",
        "reason": "metric_cell_only",
        "evaluation_is_valid": True,
        "entered_cell": False,
        "elite_retained": False,
        "pareto_frontier_retained": False,
        "pareto_frontier_replaced_ids": [],
        "search_state_changed": True,
    }
    before = json.dumps(event, sort_keys=True)
    status = classify_admission(
        event, CandidateStatusPolicy(sampling_eligibility_scope="cell_occupants")
    )
    assert json.dumps(event, sort_keys=True) == before
    assert status.retention_reason == "archive_metric_cell"
    assert status.eligibility_reason == "secondary_archive_only"
