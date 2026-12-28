"""Checkpoint journal discriminators are validated before replay."""

from copy import deepcopy
import random

import pytest

from libreevolve.core import controller_checkpoint as cc
from libreevolve.core.candidate import CandidateWorkspace
from libreevolve.core.evaluator import EvaluationResult


@pytest.fixture(scope="module")
def record():
    workspace = CandidateWorkspace.from_code("x = 1\n").to_dict()
    result = cc.evaluation_result_record(EvaluationResult(
        fitness=1.0, metrics={}, is_valid=True, stages=[], elapsed_sec=0.0
    ))
    journal = (
        {"kind": "proposal_intent", "step": 0, "parent_id": "parent", "strategy": "explore"},
        {"kind": "proposal", "step": 0, "candidate_id": "candidate", "parent_id": "parent",
         "strategy": "explore", "workspace": workspace},
        {"kind": "dispatch", "candidate_id": "candidate"},
        {"kind": "admission", "step": 0, "candidate_id": "candidate",
         "status": "evaluated", "result": result},
    )
    return cc.ControllerCheckpoint(
        run_fingerprint="0" * 64, cursor=cc.ControllerCursor(0, 0, 1, 2, 2, 0),
        journal=journal, pending=(), rng_state=cc.serialize_rng_state(random.Random(1)),
        budget_snapshot={}, budget_counters={},
    ).to_record()


def _event(record, kind):
    return next((i, e) for i, e in enumerate(record["payload"]["journal"]) if e["kind"] == kind)


def _rehash(record):
    record["payload_sha256"] = cc._sha256_json(record["payload"])
    return record


def _with_resolution(record):
    record = deepcopy(record)
    index, dispatch = _event(record, "dispatch")
    record["payload"]["journal"][index + 1:index + 1] = [
        {"kind": "dispatch_resolved", "candidate_id": dispatch["candidate_id"], "outcome": "lost"},
        dict(dispatch),
    ]
    return _rehash(record)


@pytest.mark.parametrize("kind,field", [
    ("proposal", "kind"),
    ("proposal", "strategy"),
    ("proposal_intent", "strategy"),
    ("dispatch_resolved", "outcome"),
    ("admission", "status"),
])
@pytest.mark.parametrize("value", [[], {}, None, 3, "", "unknown"])
def test_invalid_tags_are_corrupt_with_position(record, kind, field, value):
    record = _with_resolution(record) if kind == "dispatch_resolved" else deepcopy(record)
    index, event = _event(record, kind)
    event[field] = value
    if field == "status":
        event["result"] = None
    _rehash(record)
    with pytest.raises(cc.ControllerCheckpointCorruptError, match=rf"journal\[{index}\]"):
        cc.ControllerCheckpoint.from_record(record)


@pytest.mark.parametrize("status", ["evaluated", "failed", "timed_out", "cancelled",
                                    "llm_mutation_failed", "prompt_guard_blocked"])
def test_terminal_admission_statuses_round_trip(record, status):
    record = deepcopy(record)
    _, event = _event(record, "admission")
    event["status"] = status
    if status != "evaluated":
        event["result"] = None
    _rehash(record)
    assert cc.ControllerCheckpoint.from_record(record).to_record() == record


@pytest.mark.parametrize("status", ["failed", "timed_out", "cancelled",
                                    "llm_mutation_failed", "prompt_guard_blocked"])
def test_non_evaluated_admission_rejects_result(record, status):
    record = deepcopy(record)
    index, event = _event(record, "admission")
    event["status"] = status
    with pytest.raises(cc.ControllerCheckpointCorruptError, match=rf"journal\[{index}\].result"):
        cc.ControllerCheckpoint.from_record(_rehash(record))


def test_evaluated_admission_requires_result(record):
    record = deepcopy(record)
    _, event = _event(record, "admission")
    event["result"] = None
    with pytest.raises(cc.ControllerCheckpointCorruptError):
        cc.ControllerCheckpoint.from_record(_rehash(record))


def test_digest_precedes_tag_validation(record):
    record = deepcopy(record)
    _, event = _event(record, "proposal")
    event["strategy"] = []
    with pytest.raises(cc.ControllerCheckpointCorruptError) as exc:
        cc.ControllerCheckpoint.from_record(record)
    assert exc.value.code == "payload_digest_mismatch"


def test_pending_dispatch_round_trip(record):
    record = deepcopy(record)
    journal = record["payload"]["journal"]
    proposal_index, proposal = _event(record, "proposal")
    dispatch_index = next(i for i in range(proposal_index + 1, len(journal))
                          if journal[i]["kind"] == "dispatch"
                          and journal[i]["candidate_id"] == proposal["candidate_id"])
    record["payload"]["journal"] = journal[:dispatch_index + 1]
    record["payload"]["cursor"].update(next_step=1, generations_completed=0)
    record["payload"]["pending"] = [{
        "step": proposal["step"], "candidate_id": proposal["candidate_id"],
        "parent_id": proposal["parent_id"], "generation": 1,
        "workspace": proposal["workspace"], "result": None,
    }]
    _rehash(record)
    assert cc.ControllerCheckpoint.from_record(record).to_record() == record


@pytest.mark.parametrize("strategy", ["explore", "exploit"])
def test_proposal_strategies_round_trip(record, strategy):
    record = deepcopy(record)
    for kind in ("proposal_intent", "proposal"):
        _, event = _event(record, kind)
        event["strategy"] = strategy
    _rehash(record)
    assert cc.ControllerCheckpoint.from_record(record).to_record() == record


@pytest.mark.parametrize("outcome", ["lost", "not_started"])
def test_dispatch_outcomes_round_trip(record, outcome):
    record = _with_resolution(record)
    _, event = _event(record, "dispatch_resolved")
    event["outcome"] = outcome
    _rehash(record)
    assert cc.ControllerCheckpoint.from_record(record).to_record() == record


def test_journal_fields_remain_strict(record):
    record = deepcopy(record)
    index, event = _event(record, "proposal")
    event["extra"] = True
    with pytest.raises(cc.ControllerCheckpointCorruptError, match=rf"journal\[{index}\]"):
        cc.ControllerCheckpoint.from_record(_rehash(record))
