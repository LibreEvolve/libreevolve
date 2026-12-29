import copy
from concurrent.futures import ThreadPoolExecutor
from threading import Event, Thread

import pytest

from libreevolve.ttt.gym_contract import Evaluation, Gym, Task


def verifier(task, program):
    return Evaluation(valid=program != "bad", score=float(len(program)))


def gym():
    return Gym("verifier-v1", verifier)


def task():
    return Task("task", "training instructions", ("training example",))


def transcript():
    g = gym()
    g.reset(task(), 17, "seed")
    records = []
    for code in ("one", "two", "three"):
        parent = g.sample_parent()
        prompt = g.prepare_prompt(parent)
        proposal = g.propose(parent, code)
        result = g.verify(proposal)
        records.append((parent, prompt, proposal, result, g.insert(result)))
    return records, g.archive


def test_seeded_transcripts_and_training_prompt():
    assert transcript() == transcript()
    g = gym()
    g.reset(task(), 1, "seed")
    prompt = g.prepare_prompt(g.sample_parent())
    assert prompt.instructions == "training instructions"
    assert prompt.examples == ("training example",)
    assert prompt.parent.code == "seed"


def test_initial_program_and_verifier_binding():
    g = gym()
    with pytest.raises(ValueError):
        g.reset(task(), 0, "bad")
    assert g.archive == ()
    with pytest.raises(RuntimeError):
        g.sample_parent()
    with pytest.raises(AttributeError):
        g.verifier_identity = "replacement"
    with pytest.raises(TypeError):
        g.reset(task(), 1, "seed", verifier=verifier)
    g.reset(task(), 0, "seed")
    assert g.verifier_identity == "verifier-v1"
    assert g.sample_parent().code == "seed"


def test_results_must_match_and_be_used_once():
    g = gym()
    g.reset(task(), 1, "seed")
    p = g.propose(g.sample_parent(), "child")
    r = g.verify(p)
    before = g.archive
    with pytest.raises(ValueError):
        g.insert(r._replace(evaluation=Evaluation(True, 100)))
    assert g.archive == before
    assert g.insert(r).code == "child"
    with pytest.raises(ValueError):
        g.insert(r)
    invalid = g.verify(g.propose(g.sample_parent(), "bad"))
    before = g.archive
    with pytest.raises(ValueError):
        g.insert(invalid)
    assert g.archive == before
    with pytest.raises(ValueError):
        g.insert(invalid)


def test_reset_invalidates_work_and_archive_is_immutable():
    g = gym()
    g.reset(task(), 1, "seed")
    parent = g.sample_parent()
    proposal = g.propose(parent, "child")
    result = g.verify(proposal)
    view = g.archive
    with pytest.raises(AttributeError):
        view[0].code = "changed"
    g.reset(Task("second", "new", ()), 2, "new seed")
    assert [p.code for p in g.archive] == ["new seed"]
    for action in (lambda: g.insert(result), lambda: g.verify(proposal),
                   lambda: g.prepare_prompt(parent), lambda: g.propose(parent, "other")):
        with pytest.raises(ValueError):
            action()
    assert view[0].code == "seed"


def test_shared_records_have_no_writable_instance_dictionary():
    g = gym()
    training = task()
    seed = g.reset(training, 1, "seed")
    prompt = g.prepare_prompt(seed)
    proposal = g.propose(seed, "bad")
    result = g.verify(proposal)

    for record in (training, seed, seed.evaluation, prompt, proposal,
                   result, result.evaluation, g.archive[0]):
        with pytest.raises(AttributeError):
            record.__dict__

    with pytest.raises(ValueError):
        g.insert(result)
    assert g.archive[0].code == "seed"
    assert g.prepare_prompt(g.sample_parent()).parent.code == "seed"


def test_reinitializing_shared_records_cannot_change_gym_state():
    g = gym()
    training = task()
    seed = g.reset(training, 1, "seed")
    rejected = g.verify(g.propose(seed, "bad"))
    accepted = g.verify(g.propose(seed, "child"))

    attempts = (
        (training, ("other", "changed instructions", ())),
        (rejected.evaluation, (True, 100.0)),
        (accepted.proposal, (accepted.proposal.episode, accepted.proposal.index, seed, "bad")),
        (accepted, (rejected.proposal, "other verifier", rejected.evaluation)),
        (g.archive[0], (seed.episode, seed.index, "changed seed", seed.evaluation, None)),
        (seed.evaluation, (False, 0.0)),
    )
    for record, args in attempts:
        before = tuple(record)
        try:
            record.__init__(*args)
        except TypeError:
            pass
        assert tuple(record) == before

    with pytest.raises(ValueError):
        g.insert(rejected)
    assert g.insert(accepted).code == "child"
    prompt = g.prepare_prompt(seed)
    assert prompt.instructions == "training instructions"
    assert prompt.parent.code == "seed"
    assert prompt.parent.evaluation.valid


def test_task_and_evaluation_replacements_preserve_validation():
    with pytest.raises(ValueError):
        task()._replace(examples=["mutable"])
    with pytest.raises(ValueError):
        Evaluation(True, 1.0)._replace(score=float("nan"))
    with pytest.raises(ValueError):
        Evaluation._make((True, float("inf")))


def test_inflight_verification_cannot_cross_reset():
    started, release = Event(), Event()
    def slow(task, code):
        if code == "child":
            started.set()
            assert release.wait(5)
        return verifier(task, code)
    g = Gym("v1", slow)
    g.reset(task(), 1, "seed")
    p = g.propose(g.sample_parent(), "child")
    failures = []
    def run():
        try:
            g.verify(p)
        except ValueError as exc:
            failures.append(exc)
    thread = Thread(target=run)
    thread.start()
    assert started.wait(5)
    with pytest.raises(ValueError):
        g.verify(p)
    g.reset(task(), 2, "next")
    release.set()
    thread.join(5)
    assert not thread.is_alive()
    assert len(failures) == 1
    assert [entry.code for entry in g.archive] == ["next"]


def test_reinitialization_during_verification_cannot_reuse_an_episode():
    started, release = Event(), Event()

    def slow(task, code):
        if code == "old child":
            started.set()
            assert release.wait(5)
        return verifier(task, code)

    g = Gym("v1", slow)
    seed = g.reset(task(), 1, "seed")
    old = g.propose(seed, "old child")
    with ThreadPoolExecutor(max_workers=1) as worker:
        pending = worker.submit(g.verify, old)
        try:
            assert started.wait(5)
            with pytest.raises(TypeError, match="cannot be reinitialized"):
                g.__init__("v2", lambda task, code: Evaluation(False, 0))
            assert g.verifier_identity == "v1"
            assert g.archive == (seed,)

            new_seed = g.reset(Task("second", "new", ()), 2, "next")
            new = g.propose(new_seed, "new child")
            assert new.index == old.index
            result = g.verify(new)
        finally:
            release.set()
        with pytest.raises(ValueError, match="episode was reset"):
            pending.result(timeout=5)

    child = g.insert(result)
    assert g.archive == (new_seed, child)
    assert child.code == "new child"


def test_competing_initial_resets_keep_the_newer_seed_and_task():
    started, release = Event(), Event()

    def slow_seed(training_task, code):
        if code == "older seed":
            started.set()
            assert release.wait(5)
        return verifier(training_task, code)

    g = Gym("v1", slow_seed)
    older_task = Task("older", "older instructions", ("older example",))
    winning_task = Task("winner", "winning instructions", ("winning example",))
    outcome = {}

    def reset_older():
        try:
            outcome["program"] = g.reset(older_task, 11, "older seed")
        except Exception as exc:
            outcome["error"] = exc

    thread = Thread(target=reset_older)
    thread.start()
    try:
        assert started.wait(5)
        assert g.archive == ()
        with pytest.raises(RuntimeError):
            g.sample_parent()

        winner = g.reset(winning_task, 12, "winning seed")
        assert winner.index == 0
        assert g.archive == (winner,)
    finally:
        release.set()
        thread.join(5)

    assert not thread.is_alive()
    assert "program" not in outcome
    assert isinstance(outcome.get("error"), ValueError)
    assert "episode was reset" in str(outcome["error"])
    assert g.archive == (winner,)
    sampled = g.sample_parent()
    prompt = g.prepare_prompt(sampled)
    assert prompt.instructions == "winning instructions"
    assert prompt.examples == ("winning example",)
    assert prompt.parent is winner

    child = g.insert(g.verify(g.propose(sampled, "winning child")))
    assert child.index == 1
    assert child.parent_index == 0
    assert g.archive == (winner, child)


def test_rejected_competing_reset_still_invalidates_older_seed_verification():
    started, release = Event(), Event()

    def synthetic(training_task, code):
        if code == "older seed":
            started.set()
            assert release.wait(5)
        return Evaluation(code != "rejected seed", float(len(code)))

    g = Gym("v1", synthetic)
    older_task = Task("older", "older instructions", ())
    rejected_task = Task("rejected", "rejected instructions", ())
    outcome = {}

    def reset_older():
        try:
            outcome["program"] = g.reset(older_task, 21, "older seed")
        except Exception as exc:
            outcome["error"] = exc

    thread = Thread(target=reset_older)
    thread.start()
    try:
        assert started.wait(5)
        assert g.archive == ()
        with pytest.raises(RuntimeError):
            g.sample_parent()

        with pytest.raises(ValueError, match="initial program did not verify"):
            g.reset(rejected_task, 22, "rejected seed")
        assert g.archive == ()
    finally:
        release.set()
        thread.join(5)

    assert not thread.is_alive()
    assert "program" not in outcome
    assert isinstance(outcome.get("error"), ValueError)
    assert "episode was reset" in str(outcome["error"])
    assert g.archive == ()

    recovered_task = Task("recovered", "recovered instructions", ())
    recovered = g.reset(recovered_task, 23, "recovered seed")
    assert recovered.index == 0
    assert g.archive == (recovered,)
    prompt = g.prepare_prompt(g.sample_parent())
    assert prompt.instructions == "recovered instructions"
    assert prompt.parent is recovered


def test_verifier_failure_and_invalid_score_fail_closed():
    def broken(task, code):
        if code == "raise":
            raise RuntimeError("failed")
        if code == "nan":
            return Evaluation(True, float("nan"))
        return verifier(task, code)
    g = Gym("v1", broken)
    g.reset(task(), 1, "seed")
    for code in ("raise", "nan"):
        p = g.propose(g.sample_parent(), code)
        with pytest.raises((RuntimeError, ValueError)):
            g.verify(p)
        with pytest.raises(ValueError):
            g.verify(p)
    assert len(g.archive) == 1


def test_active_gym_rejects_shallow_copy_without_disrupting_pending_work():
    g = gym()
    parent = g.reset(task(), 1, "seed")
    result = g.verify(g.propose(parent, "one"))

    with pytest.raises(TypeError):
        copy.copy(g)

    first = g.insert(result)
    second = g.insert(g.verify(g.propose(first, "two")))
    assert [entry.index for entry in g.archive] == [0, 1, 2]
    assert second.parent_index == first.index


def test_foreign_records_and_invalid_reset_do_not_change_episode():
    left, right = gym(), gym()
    left.reset(task(), 4, "seed")
    right.reset(task(), 4, "seed")
    foreign = right.sample_parent()
    before = left.archive
    with pytest.raises(ValueError):
        left.propose(foreign, "child")
    with pytest.raises(ValueError):
        left.reset(task(), True, "seed")
    assert left.archive == before
    foreign_result = right.verify(right.propose(foreign, "child"))
    with pytest.raises(ValueError):
        left.insert(foreign_result)
    assert left.archive == before


def test_failed_new_seed_invalidates_old_episode():
    g = gym()
    g.reset(task(), 1, "seed")
    result = g.verify(g.propose(g.sample_parent(), "child"))
    with pytest.raises(ValueError):
        g.reset(task(), 2, "bad")
    assert g.archive == ()
    with pytest.raises(ValueError):
        g.insert(result)
    g.reset(task(), 3, "new")
    assert g.sample_parent().code == "new"


class MutableText(str):
    def __str__(self):
        return getattr(self, "display", super().__str__())


class MutableExamples(tuple):
    pass


def test_reset_rejects_mutable_code_before_verification():
    calls = []

    def record(task, code):
        calls.append(str(code))
        return verifier(task, code)

    g = Gym("v1", record)
    seed = g.reset(task(), 1, "seed")
    with pytest.raises(ValueError):
        g.reset(task(), 2, MutableText("replacement"))
    assert calls == ["seed"]
    assert g.archive == (seed,)


def test_propose_rejects_mutable_code_before_allocating_index():
    g = gym()
    seed = g.reset(task(), 1, "seed")
    with pytest.raises(ValueError):
        g.propose(seed, MutableText("child"))
    assert g.propose(seed, "child").index == 1


@pytest.mark.parametrize("field, value", [
    ("identity", MutableText("task")),
    ("instructions", MutableText("instructions")),
    ("examples", (MutableText("example"),)),
    ("examples", MutableExamples(("example",))),
])
def test_task_rejects_mutable_training_fields(field, value):
    with pytest.raises(ValueError):
        task()._replace(**{field: value})


def test_verifier_identity_rejects_mutable_text():
    with pytest.raises(ValueError):
        Gym(MutableText("v1"), verifier)


@pytest.mark.parametrize("numeric_type", [int, float])
def test_evaluation_rejects_mutable_scores(numeric_type):
    class MutableScore(numeric_type):
        pass

    with pytest.raises(ValueError):
        Evaluation(True, MutableScore(1))
