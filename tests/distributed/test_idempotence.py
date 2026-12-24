"""Exactly-once admission under duplicated, reordered and replayed delivery.

Everything here is offline: programs are tiny fictional snippets, the archive
is a real ``ProgramDatabase`` in a temporary run directory, and crashes are
simulated by abandoning a reducer or injecting a failure at a durability
boundary.
"""

from __future__ import annotations

import json
import random
import threading
from pathlib import Path

import pytest

from libreevolve.core.config import Config
from libreevolve.core.database import ProgramDatabase
from libreevolve.core.jsonl_writer import JsonlWriter
from libreevolve.distributed import admission_reducer as ar
from libreevolve.distributed.admission_reducer import (
    AdmissionReducer,
    AdmissionReducerFailed,
    AdmissionReplayError,
    AdmissionTarget,
    CompletionMessage,
    program_from_record,
    program_to_record,
)
from libreevolve.population.program import Program


SCORES = [0.31, 0.72, 0.55, 0.72, 0.18, 0.9, 0.44, 0.63, 0.05, 0.81]
COSTS = [1.5, 0.25, 2.0, 1.0, 0.75, 3.0, 0.5, 1.25, 0.1, 2.5]


def _objective_schema() -> dict:
    return {
        "metrics": [
            {
                "name": "score",
                "primary": True,
                "direction": "maximize",
                "bounds": [0.0, 1.0],
            }
        ],
        "primary_metric": "score",
        "primary_bounds": [0.0, 1.0],
        "metric_count": 1,
    }


def _program(index: int) -> Program:
    score = SCORES[index]
    valid = index != 4  # one invalid evaluation exercises the rejection path
    return Program(
        id=f"cand-{index}",
        code=f"def solve():\n    return {index}\n" + "# pad\n" * index,
        fitness=score,
        generation=1 + index // 3,
        parent_id=None if index == 0 else "cand-0",
        lineage=[] if index == 0 else ["cand-0"],
        metrics={"score": score},
        evaluation={"is_valid": valid, "fitness": score},
        metadata={"note": f"fictional candidate {index}"},
    )


def _messages(count: int = len(SCORES)) -> list[CompletionMessage]:
    return [
        CompletionMessage.from_program(
            f"completion-{index}",
            index,
            _program(index),
            budget_cost=COSTS[index],
        )
        for index in range(count)
    ]


class CountingTarget:
    """A real ProgramDatabase target that also counts admit calls per program."""

    def __init__(self, root: Path) -> None:
        self.database = ProgramDatabase(
            Config(log_dir=str(root), problem_name="fictional"),
            objective_schema=_objective_schema(),
            rng=random.Random(7),
        )
        self.calls: dict[str, int] = {}
        base = AdmissionTarget.for_program_database(self.database, threshold=0.0)

        def admit(program: Program):
            self.calls[program.id] = self.calls.get(program.id, 0) + 1
            return base.admit(program)

        self.target = AdmissionTarget(admit=admit, archive_state=base.archive_state)


@pytest.fixture
def fresh_target(tmp_path):
    counter = {"n": 0}

    def make() -> CountingTarget:
        counter["n"] += 1
        return CountingTarget(tmp_path / f"run-{counter['n']}")

    return make


def _noisy_schedule(
    messages: list[CompletionMessage], seed: int, copies: int = 3
) -> list[CompletionMessage]:
    rng = random.Random(seed)
    schedule = [
        message.redelivered(f"delivery-{message.completion_id}-{attempt}")
        for message in messages
        for attempt in range(rng.randint(1, copies))
    ]
    rng.shuffle(schedule)
    return schedule


def _deliver_until_acknowledged(
    reducer: AdmissionReducer,
    messages: list[CompletionMessage],
    schedule: list[CompletionMessage],
) -> None:
    """Model an at-least-once sender: redeliver everything not yet acknowledged."""

    acknowledged: set[str] = set()
    for message in schedule:
        if reducer.deliver(message).acknowledged:
            acknowledged.add(message.completion_id)
    while len(acknowledged) < len(messages):
        for message in messages:
            if message.completion_id not in acknowledged:
                if reducer.deliver(message.redelivered("retry")).acknowledged:
                    acknowledged.add(message.completion_id)


def _digests(reducer: AdmissionReducer) -> tuple[str, str, str]:
    return (
        reducer.archive_digest(),
        reducer.budget_digest(),
        reducer.admission_digest(),
    )


def _baseline(make, budget_limit=None) -> tuple[str, str, str]:
    target = make()
    reducer = AdmissionReducer(target.target, budget_limit=budget_limit)
    for message in _messages():
        assert reducer.deliver(message).status == ar.STATUS_APPLIED
    return _digests(reducer)


# --------------------------------------------------------------------------- order


@pytest.mark.parametrize("seed", [0, 1, 2, 3, 4, 5])
def test_duplicates_and_out_of_order_retries_reach_identical_digests(
    fresh_target, seed
):
    baseline = _baseline(fresh_target)
    messages = _messages()
    target = fresh_target()
    reducer = AdmissionReducer(target.target)

    _deliver_until_acknowledged(reducer, messages, _noisy_schedule(messages, seed))

    assert _digests(reducer) == baseline
    assert target.calls == {f"cand-{i}": 1 for i in range(len(messages))}
    assert [item.sequence for item in reducer.applied()] == list(range(len(messages)))
    assert reducer.budget_spent == pytest.approx(sum(COSTS))
    snapshot = reducer.snapshot()
    assert snapshot["applied_count"] == len(messages)
    assert snapshot["buffered_sequences"] == []
    assert snapshot["conflicts"] == []
    assert snapshot["distributed"] is False


def test_admission_order_follows_sequence_not_arrival(fresh_target):
    target = fresh_target()
    reducer = AdmissionReducer(target.target)
    messages = _messages(4)

    for message in reversed(messages[1:]):
        outcome = reducer.deliver(message)
        assert outcome.status == ar.STATUS_BUFFERED
        assert outcome.acknowledged is False
        assert outcome.reason == ar.REASON_AWAITING_SEQUENCE
    assert target.calls == {}

    outcome = reducer.deliver(messages[0])
    assert outcome.status == ar.STATUS_APPLIED
    assert [item.sequence for item in outcome.applied] == [0, 1, 2, 3]
    assert list(target.calls) == ["cand-0", "cand-1", "cand-2", "cand-3"]
    events = [item.decision["program_id"] for item in reducer.applied()]
    assert events == ["cand-0", "cand-1", "cand-2", "cand-3"]

    # The earlier buffered deliveries were not acknowledged; their redelivery is.
    for message in messages[1:]:
        again = reducer.deliver(message.redelivered("second"))
        assert again.status == ar.STATUS_DUPLICATE
        assert again.acknowledged is True
        assert again.applied == ()


def test_redelivery_while_buffered_is_not_acknowledged(fresh_target):
    reducer = AdmissionReducer(fresh_target().target)
    messages = _messages(2)
    reducer.deliver(messages[1])
    outcome = reducer.deliver(messages[1].redelivered("dup"))
    assert outcome.status == ar.STATUS_BUFFERED
    assert outcome.acknowledged is False
    assert reducer.snapshot()["buffered_sequences"] == [1]


def test_deliveries_beyond_the_window_are_deferred(fresh_target):
    target = fresh_target()
    reducer = AdmissionReducer(target.target, buffer_window=2)
    messages = _messages(4)

    outcome = reducer.deliver(messages[2])
    assert outcome.status == ar.STATUS_DEFERRED
    assert outcome.reason == ar.REASON_OUTSIDE_WINDOW
    assert outcome.acknowledged is False
    assert reducer.snapshot()["buffered_sequences"] == []

    reducer.deliver(messages[1])
    reducer.deliver(messages[0])
    assert reducer.deliver(messages[3]).status == ar.STATUS_BUFFERED
    assert reducer.deliver(messages[2]).status == ar.STATUS_APPLIED
    assert reducer.next_sequence == 4
    assert target.calls == {f"cand-{i}": 1 for i in range(4)}


def test_concurrent_duplicate_deliveries_admit_each_completion_once(fresh_target):
    baseline = _baseline(fresh_target)
    messages = _messages()
    target = fresh_target()
    reducer = AdmissionReducer(target.target)
    schedules = [_noisy_schedule(messages, seed, copies=2) for seed in range(4)]
    barrier = threading.Barrier(len(schedules))

    def run(schedule):
        barrier.wait()
        for message in schedule:
            reducer.deliver(message)

    threads = [threading.Thread(target=run, args=(s,)) for s in schedules]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(30)
    assert not any(thread.is_alive() for thread in threads)
    _deliver_until_acknowledged(reducer, messages, [])

    assert _digests(reducer) == baseline
    assert target.calls == {f"cand-{i}": 1 for i in range(len(messages))}


# --------------------------------------------------------------------------- budget


@pytest.mark.parametrize("seed", [11, 12, 13])
def test_budget_exhaustion_is_order_invariant_and_charged_once(fresh_target, seed):
    limit = 5.0
    baseline = _baseline(fresh_target, budget_limit=limit)
    messages = _messages()
    target = fresh_target()
    reducer = AdmissionReducer(target.target, budget_limit=limit)

    _deliver_until_acknowledged(reducer, messages, _noisy_schedule(messages, seed))

    assert _digests(reducer) == baseline
    decisions = {item.completion_id: item for item in reducer.applied()}
    exhausted = [
        cid
        for cid, item in decisions.items()
        if item.decision.get("reason") == ar.REASON_BUDGET_EXHAUSTED
    ]
    # Costs 1.5 + 0.25 + 2.0 + 1.0 = 4.75; cost 0.75 would exceed 5.0, 0.1 fits.
    assert exhausted == [f"completion-{i}" for i in (4, 5, 6, 7, 9)]
    assert decisions["completion-8"].budget_charge == pytest.approx(0.1)
    assert reducer.budget_spent == pytest.approx(4.85)
    assert reducer.budget_spent <= limit
    assert set(target.calls) == {f"cand-{i}" for i in (0, 1, 2, 3, 8)}
    assert all(count == 1 for count in target.calls.values())


# --------------------------------------------------------------------------- conflicts


def test_conflicting_payload_for_an_applied_completion_is_rejected(fresh_target):
    target = fresh_target()
    reducer = AdmissionReducer(target.target)
    messages = _messages(2)
    reducer.deliver(messages[0])
    before = _digests(reducer)

    forged = CompletionMessage.from_program(
        "completion-0", 0, _program(0), budget_cost=99.0
    )
    outcome = reducer.deliver(forged)

    assert outcome.status == ar.STATUS_CONFLICT
    assert outcome.reason == ar.REASON_PAYLOAD_CONFLICT
    assert outcome.acknowledged is False
    assert _digests(reducer) == before
    assert target.calls == {"cand-0": 1}
    assert reducer.snapshot()["conflicts"][0]["reason"] == ar.REASON_PAYLOAD_CONFLICT


def test_conflicting_payload_for_a_buffered_completion_is_rejected(fresh_target):
    reducer = AdmissionReducer(fresh_target().target)
    messages = _messages(2)
    reducer.deliver(messages[1])
    forged = CompletionMessage.from_program(
        "completion-1", 1, _program(1), budget_cost=7.0
    )
    assert reducer.deliver(forged).reason == ar.REASON_PAYLOAD_CONFLICT
    reducer.deliver(messages[0])
    assert reducer.applied()[1].payload_sha256 == messages[1].payload_sha256


def test_second_completion_for_a_sequence_is_rejected(fresh_target):
    target = fresh_target()
    reducer = AdmissionReducer(target.target)
    messages = _messages(3)
    reducer.deliver(messages[0])
    reducer.deliver(messages[2])

    applied_slot = CompletionMessage.from_program("other-0", 0, _program(5))
    buffered_slot = CompletionMessage.from_program("other-2", 2, _program(6))
    assert reducer.deliver(applied_slot).reason == ar.REASON_SEQUENCE_CONFLICT
    assert reducer.deliver(buffered_slot).reason == ar.REASON_SEQUENCE_CONFLICT
    reducer.deliver(messages[1])
    assert target.calls == {"cand-0": 1, "cand-1": 1, "cand-2": 1}


def test_reused_program_id_under_a_new_completion_is_rejected(fresh_target):
    target = fresh_target()
    reducer = AdmissionReducer(target.target)
    messages = _messages(2)
    reducer.deliver(messages[0])

    reused = CompletionMessage.from_program("completion-x", 1, _program(0))
    outcome = reducer.deliver(reused)
    assert outcome.reason == ar.REASON_PROGRAM_ID_CONFLICT
    assert reducer.next_sequence == 1
    assert reducer.deliver(messages[1]).status == ar.STATUS_APPLIED


# --------------------------------------------------------------------------- restart


@pytest.mark.parametrize("crash_after", [0, 3, 7, 10])
def test_crash_and_restart_with_replayed_deliveries_admits_exactly_once(
    fresh_target, tmp_path, crash_after
):
    baseline = _baseline(fresh_target)
    messages = _messages()
    ledger = tmp_path / "ledger" / "admissions.jsonl"

    first = AdmissionReducer(fresh_target().target, ledger)
    for message in _noisy_schedule(messages[:crash_after], seed=crash_after):
        first.deliver(message)
    # Simulated crash: the reducer and its in-memory archive are abandoned.
    del first

    target = fresh_target()
    reopened = AdmissionReducer(target.target, ledger)
    assert reopened.snapshot()["replayed_count"] == crash_after
    assert reopened.next_sequence == crash_after
    _deliver_until_acknowledged(
        reopened, messages, _noisy_schedule(messages, seed=100 + crash_after)
    )

    assert _digests(reopened) == baseline
    assert target.calls == {f"cand-{i}": 1 for i in range(len(messages))}
    records = [json.loads(line) for line in ledger.read_text("utf-8").splitlines()]
    assert [r["completion_id"] for r in records] == [m.completion_id for m in messages]

    # A third process sees the same state and treats everything as duplicate.
    third = AdmissionReducer(fresh_target().target, ledger)
    assert _digests(third) == baseline
    assert all(
        third.deliver(m).status == ar.STATUS_DUPLICATE for m in messages
    )


def test_buffered_deliveries_are_redelivered_after_a_crash(fresh_target, tmp_path):
    baseline = _baseline(fresh_target)
    messages = _messages()
    ledger = tmp_path / "admissions.jsonl"
    first = AdmissionReducer(fresh_target().target, ledger)
    for message in messages[1:]:
        assert first.deliver(message).acknowledged is False
    del first

    reopened = AdmissionReducer(fresh_target().target, ledger)
    assert reopened.next_sequence == 0
    _deliver_until_acknowledged(reopened, messages, list(reversed(messages)))
    assert _digests(reopened) == baseline


def test_crash_between_admit_and_ledger_append_is_recovered(
    fresh_target, tmp_path, monkeypatch
):
    baseline = _baseline(fresh_target)
    messages = _messages()
    ledger = tmp_path / "admissions.jsonl"
    first = AdmissionReducer(fresh_target().target, ledger)
    for message in messages[:3]:
        first.deliver(message)

    def lost_append(self, record, *, operation_id=None):
        raise OSError("simulated power loss before the ledger line")

    monkeypatch.setattr(JsonlWriter, "append", lost_append)
    with pytest.raises(OSError):
        first.deliver(messages[3])
    with pytest.raises(AdmissionReducerFailed):
        first.deliver(messages[4])
    assert first.snapshot()["failed"] is True
    monkeypatch.undo()

    target = fresh_target()
    reopened = AdmissionReducer(target.target, ledger)
    assert reopened.next_sequence == 3
    _deliver_until_acknowledged(reopened, messages, _noisy_schedule(messages, 9))
    assert _digests(reopened) == baseline
    assert target.calls["cand-3"] == 1


def test_crash_inside_a_pending_journal_transaction_commits_once(
    fresh_target, tmp_path, monkeypatch
):
    baseline = _baseline(fresh_target)
    messages = _messages()
    ledger = tmp_path / "admissions.jsonl"
    first = AdmissionReducer(fresh_target().target, ledger)
    for message in messages[:5]:
        first.deliver(message)

    original = JsonlWriter._apply_transaction

    def crash_after_journal_start(self, start, *, initial):
        if initial:
            raise OSError("simulated crash after the journal start record")
        return original(self, start, initial=initial)

    monkeypatch.setattr(JsonlWriter, "_apply_transaction", crash_after_journal_start)
    with pytest.raises(OSError):
        first.deliver(messages[5])
    monkeypatch.undo()

    # The start record is durable, so recovery commits completion-5 from the
    # spool and replay counts it as applied; its redelivery is a duplicate.
    target = fresh_target()
    reopened = AdmissionReducer(target.target, ledger)
    assert reopened.next_sequence == 6
    assert reopened.deliver(messages[5]).status == ar.STATUS_DUPLICATE
    _deliver_until_acknowledged(reopened, messages, _noisy_schedule(messages, 21))
    assert _digests(reopened) == baseline
    assert target.calls["cand-5"] == 1
    lines = ledger.read_text("utf-8").splitlines()
    assert len(lines) == len(messages)


def test_budget_limit_change_on_restart_fails_closed(fresh_target, tmp_path):
    ledger = tmp_path / "admissions.jsonl"
    first = AdmissionReducer(fresh_target().target, ledger, budget_limit=5.0)
    first.deliver(_messages(1)[0])
    with pytest.raises(AdmissionReplayError, match="budget_limit"):
        AdmissionReducer(fresh_target().target, ledger, budget_limit=6.0)


def test_tampered_ledger_decision_fails_closed(fresh_target, tmp_path):
    ledger = tmp_path / "admissions.jsonl"
    first = AdmissionReducer(fresh_target().target, ledger)
    for message in _messages(2):
        first.deliver(message)
    records = [json.loads(line) for line in ledger.read_text("utf-8").splitlines()]
    records[1]["decision"]["admitted"] = not records[1]["decision"]["admitted"]
    ledger.write_text(
        "".join(json.dumps(r) + "\n" for r in records), encoding="utf-8", newline="\n"
    )
    with pytest.raises(AdmissionReplayError, match="different decision"):
        AdmissionReducer(fresh_target().target, ledger)


def test_replay_into_a_nonempty_target_fails_closed(fresh_target, tmp_path):
    ledger = tmp_path / "admissions.jsonl"
    target = fresh_target()
    first = AdmissionReducer(target.target, ledger)
    first.deliver(_messages(1)[0])
    # Reusing the already-populated database is not a fresh target.
    with pytest.raises(AdmissionReplayError, match="must start empty"):
        AdmissionReducer(target.target, ledger)


def test_ledger_with_a_sequence_gap_fails_closed(fresh_target, tmp_path):
    ledger = tmp_path / "admissions.jsonl"
    first = AdmissionReducer(fresh_target().target, ledger)
    for message in _messages(3):
        first.deliver(message)
    records = [json.loads(line) for line in ledger.read_text("utf-8").splitlines()]
    del records[1]
    gap = tmp_path / "gap.jsonl"
    gap.write_text(
        "".join(json.dumps(r) + "\n" for r in records), encoding="utf-8", newline="\n"
    )
    with pytest.raises(AdmissionReplayError, match="contiguous"):
        AdmissionReducer(fresh_target().target, gap)


# --------------------------------------------------------------------------- contract


def test_redelivery_id_is_excluded_from_the_identity_digest():
    message = _messages(1)[0]
    assert message.redelivered("x").payload_sha256 == message.payload_sha256
    assert message.redelivered("x") != message
    changed = CompletionMessage.from_program(
        message.completion_id, message.sequence, _program(0), budget_cost=0.0
    )
    assert changed.payload_sha256 != message.payload_sha256


def test_program_record_round_trip_is_exact():
    program = _program(3)
    record = program_to_record(program)
    rebuilt = program_from_record(record)
    assert program_to_record(rebuilt) == record
    assert rebuilt.files == program.files
    assert rebuilt.fitness == program.fitness
    assert rebuilt is not program

    unevaluated = Program(id="blank", code="x = 1\n")
    assert program_from_record(program_to_record(unevaluated)).fitness == float("-inf")


def test_message_validation_rejects_malformed_input():
    record = program_to_record(_program(0))
    with pytest.raises(ValueError, match="completion_id"):
        CompletionMessage(" bad", 0, record)
    with pytest.raises(ValueError, match="sequence"):
        CompletionMessage("ok", -1, record)
    with pytest.raises(ValueError, match="sequence"):
        CompletionMessage("ok", True, record)
    with pytest.raises(ValueError, match="budget_cost"):
        CompletionMessage("ok", 0, record, budget_cost=float("nan"))
    with pytest.raises(ValueError, match="budget_cost"):
        CompletionMessage("ok", 0, record, budget_cost=-1)
    with pytest.raises(ValueError, match="fields mismatch"):
        CompletionMessage("ok", 0, {**record, "extra": 1})
    with pytest.raises(ValueError, match="buffer_window"):
        AdmissionReducer(AdmissionTarget(admit=lambda p: {}), buffer_window=0)
    with pytest.raises(ValueError, match="budget_limit"):
        AdmissionReducer(AdmissionTarget(admit=lambda p: {}), budget_limit=-2)


def test_admit_failure_stops_the_reducer():
    calls = []

    def admit(program):
        calls.append(program.id)
        if program.id == "cand-1":
            raise RuntimeError("archive exploded")
        return {"program_id": program.id, "admitted": True}

    reducer = AdmissionReducer(AdmissionTarget(admit=admit))
    messages = _messages(3)
    reducer.deliver(messages[0])
    with pytest.raises(RuntimeError, match="exploded"):
        reducer.deliver(messages[1])
    with pytest.raises(AdmissionReducerFailed):
        reducer.deliver(messages[2])
    assert calls == ["cand-0", "cand-1"]


def test_archive_digest_without_archive_state_covers_ordered_decisions():
    def admit(program):
        return {"program_id": program.id, "admitted": program.fitness > 0.5}

    first = AdmissionReducer(AdmissionTarget(admit=admit))
    second = AdmissionReducer(AdmissionTarget(admit=admit))
    messages = _messages()
    for message in messages:
        first.deliver(message)
    _deliver_until_acknowledged(second, messages, _noisy_schedule(messages, 3))
    assert _digests(first) == _digests(second)
