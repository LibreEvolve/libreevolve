import asyncio
import time
from threading import Event, Lock, Thread

import pytest

from libreevolve.ttt.batched_proposal import ParentIdentity, run_batch
from libreevolve.ttt.gym_contract import Evaluation, Gym, Task


def make_gym(verifier=None):
    return Gym("local-v1", verifier or
               (lambda task, code: Evaluation(code != "invalid", len(code))))


def setup(g=None):
    g = g or make_gym()
    seed = g.reset(Task("task", "instructions", ("example",)), 7, "seed")
    return g, seed


def test_reversed_verification_completion_commits_in_slot_order():
    started = Event()
    release_first = Event()

    def verifier(task, code):
        if code == "seed":
            return Evaluation(True, len(code))
        if code == "slot-0":
            started.set()
            assert release_first.wait(3)
        else:
            assert started.wait(3)
        return Evaluation(True, len(code))

    completed = []
    lock = Lock()

    def proposer(prompt, slot):
        return f"slot-{slot.slot_index}"

    # Let the later slots complete while slot zero is still waiting.
    def release_after_later_slots():
        assert started.wait(3)
        deadline = time.monotonic() + 3
        while time.monotonic() < deadline:
            if len(completed) == 2:
                release_first.set()
                return
            time.sleep(0.005)
        release_first.set()

    original = verifier

    def observed(task, code):
        value = original(task, code)
        if code != "seed":
            with lock:
                completed.append(code)
        return value

    g = Gym("local-v1", observed)
    seed = g.reset(Task("task", "instructions", ("example",)), 7, "seed")
    releaser = Thread(target=release_after_later_slots)
    releaser.start()
    result = run_batch(g, proposer, seed=10, batch_size=1,
                       responses_per_parent=3, max_concurrency=3)
    releaser.join(3)

    assert completed[0] != "slot-0"
    assert [item.proposal.code for item in result.outcomes] == [
        "slot-0", "slot-1", "slot-2"]
    assert [item.admitted.index for item in result.outcomes] == [1, 2, 3]
    assert [item.parent_identity for item in result.outcomes] == [
        ParentIdentity(seed.episode, seed.index)] * 3
    assert [program.code for program in g.archive] == [
        "seed", "slot-0", "slot-1", "slot-2"]


def test_seeded_replay_and_pinned_parent_snapshot():
    def execute():
        g, _ = setup()
        for code in ("warm-1", "warm-2"):
            parent = g.archive[-1]
            g.insert(g.verify(g.propose(parent, code)))
        pinned = g.archive
        first = run_batch(g, lambda prompt, slot: f"child-{slot.slot_index}",
                          seed=23, batch_size=3, responses_per_parent=2,
                          max_concurrency=2)
        assert first.archive_before == pinned
        assert all(any(parent is entry for entry in pinned)
                   for parent in first.parents)
        assert all(outcome.parent_identity == ParentIdentity(
            outcome.proposal.parent.episode, outcome.proposal.parent.index)
            for outcome in first.outcomes)
        assert all(outcome.proposal.parent.index < len(pinned)
                   for outcome in first.outcomes)
        return first, g.archive

    assert execute() == execute()


def test_failed_slots_do_not_resort_successful_siblings():
    g, _ = setup()
    result = run_batch(
        g, lambda prompt, slot: "invalid" if slot.slot_index == 1
        else f"good-{slot.slot_index}",
        seed=2, batch_size=1, responses_per_parent=3, max_concurrency=3,
    )
    assert [outcome.admitted is not None for outcome in result.outcomes] == [
        True, False, True]
    assert isinstance(result.outcomes[1].error, ValueError)
    assert [program.code for program in g.archive] == [
        "seed", "good-0", "good-2"]
    assert result.outcomes[2].admitted.index == 3


@pytest.mark.parametrize("kwargs", [
    {"batch_size": 0}, {"batch_size": 33},
    {"responses_per_parent": 0}, {"responses_per_parent": 17},
    {"max_concurrency": 0}, {"max_concurrency": 33},
    {"batch_size": True}, {"responses_per_parent": 1.5},
])
def test_dimensions_are_positive_bounded_integers(kwargs):
    g, _ = setup()
    with pytest.raises(ValueError):
        run_batch(g, lambda prompt, slot: "child", seed=0, **kwargs)


def test_cancellation_waits_for_running_verifiers_and_admits_nothing(monkeypatch):
    import libreevolve.ttt.batched_proposal as module

    started = Event()
    release = Event()

    def verifier(task, code):
        if code == "seed":
            return Evaluation(True, len(code))
        started.set()
        assert release.wait(3)
        return Evaluation(True, 1)

    g, _ = setup(make_gym(verifier))
    cancellation_observed = Event()

    def cancelled_after_start(futures):
        assert started.wait(3)
        cancellation_observed.set()
        raise asyncio.CancelledError()

    monkeypatch.setattr(module, "as_completed", cancelled_after_start)
    errors = []

    def run():
        try:
            run_batch(g, lambda prompt, slot: f"child-{slot.slot_index}",
                      seed=3, batch_size=1, responses_per_parent=2,
                      max_concurrency=2)
        except BaseException as error:
            errors.append(error)

    runner = Thread(target=run)
    runner.start()
    assert cancellation_observed.wait(3)
    time.sleep(0.02)
    assert runner.is_alive()
    release.set()
    runner.join(3)
    assert not runner.is_alive()
    assert len(errors) == 1 and isinstance(errors[0], asyncio.CancelledError)
    assert [program.code for program in g.archive] == ["seed"]
