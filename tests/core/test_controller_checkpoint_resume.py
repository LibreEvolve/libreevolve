"""Offline tests for controller checkpoints and mid-generation resume.

The LLM is a deterministic in-process function and the evaluator a pure
scoring function; no network, model or subprocess calls. Interruptions are
raised deterministically from those functions (no signals, no sleeps).
"""

from __future__ import annotations

import inspect
import json
import os
from pathlib import Path
import random
import threading

import pytest

from libreevolve.core import controller_checkpoint as cc
from libreevolve.core.archive_event_replay import ArchiveEventReplayEngine
from libreevolve.core.budget import BudgetSnapshotError, RunBudget
from libreevolve.core.candidate import CandidateWorkspace
from libreevolve.core.config import Config
from libreevolve.core.controller_checkpoint import (
    CONTROLLER_CHECKPOINT_SCHEMA,
    CheckpointedGenerationController,
    ControllerCheckpoint,
    ControllerCheckpointCorruptError,
    ControllerCheckpointMismatchError,
    ControllerCheckpointMissingError,
    ControllerCursor,
    controller_checkpoint_path,
    load_controller_checkpoint,
    serialize_rng_state,
    write_controller_checkpoint,
)
from libreevolve.core.database import ProgramDatabase
from libreevolve.core.evaluator import EvaluationResult, EvaluationStageResult
from libreevolve.core.loop import evolve, restore_run_state_from_controller_checkpoint


OBJECTIVE_SCHEMA = {
    "metrics": [
        {"name": "score", "primary": True, "direction": "maximize", "bounds": [0.0, 1.0]}
    ],
    "primary_metric": "score",
    "primary_bounds": [0.0, 1.0],
    "metric_count": 1,
}
SEED = 20261224
GENERATIONS = 4
PER_GENERATION = 3
TOTAL_STEPS = GENERATIONS * PER_GENERATION


class SimulatedCrash(BaseException):
    """Stands in for a process interruption (not an ``Exception``)."""


class MockLLM:
    """Deterministic proposal function: output depends only on parent and step."""

    def __init__(self, crash_at_step: int | None = None) -> None:
        self.crash_at_step = crash_at_step
        self.calls: list[int] = []

    def __call__(self, parent, step: int) -> CandidateWorkspace:
        self.calls.append(step)
        if step == self.crash_at_step:
            raise SimulatedCrash(f"interrupted at step {step}")
        value = (sum(map(ord, parent.code)) * 31 + step * 17) % 997
        return CandidateWorkspace.from_code(f"x = {value}\n# step {step}\n")


class MockEvaluator:
    """Pure scorer; optionally crashes once on one workspace."""

    def __init__(self, crash_on_code_prefix: str | None = None) -> None:
        self.crash_on_code_prefix = crash_on_code_prefix
        self.calls: list[str] = []
        self._lock = threading.Lock()

    def __call__(self, workspace: CandidateWorkspace, diff_error: object) -> EvaluationResult:
        with self._lock:
            self.calls.append(workspace.code)
            crash = self.crash_on_code_prefix is not None and workspace.code.startswith(
                self.crash_on_code_prefix
            )
            if crash:
                self.crash_on_code_prefix = None
        if crash:
            raise SimulatedCrash("evaluator interrupted")
        value = int(workspace.code.split("=")[1].split()[0])
        score = (value % 100) / 100.0
        return EvaluationResult(
            fitness=score,
            metrics={"score": score},
            is_valid=True,
            stages=[EvaluationStageResult(name="stage1", passed=True, score=score)],
            elapsed_sec=0.0,
        )


class FakeScheduler:
    """Minimal scheduler with snapshot and restore, like ``LLMEnsemble``."""

    def __init__(self) -> None:
        self.calls = 0

    def scheduler_state(self) -> dict:
        return {"calls": self.calls}

    def restore_scheduler_state(self, state: object) -> None:
        assert isinstance(state, dict)
        self.calls = state["calls"]


SEEDS = [CandidateWorkspace.from_code(f"x = {value}\n") for value in (11, 42)]


def _config(tmp_path: Path, name: str, **overrides) -> Config:
    values = {
        "log_dir": str(tmp_path / "logs"),
        "problem_name": name,
        "n_islands": 2,
        "migration_interval": 2,
        "seed": SEED,
        "max_generations": GENERATIONS,
        "max_evaluations": 100,
        "max_llm_calls": 100,
        # Each proposal is charged one provider attempt (#284); the Config
        # default of 3 would end these runs after three proposals.
        "max_llm_provider_attempts": 100,
    }
    values.update(overrides)
    return Config(**values)


def _controller(
    tmp_path: Path,
    name: str,
    *,
    llm: MockLLM | None = None,
    evaluator: MockEvaluator | None = None,
    resume_from: ControllerCheckpoint | None = None,
    seed: int = SEED,
    scheduler: FakeScheduler | None = None,
    checkpoint_path: Path | None = None,
):
    config = _config(tmp_path, name, seed=seed)
    rng = random.Random(seed)
    db = ProgramDatabase(config, objective_schema=OBJECTIVE_SCHEMA, rng=rng)
    budget = RunBudget.from_config(config)
    run_dir = Path(config.log_dir) / config.problem_name
    llm = llm or MockLLM()
    propose = llm
    if scheduler is not None:
        def propose(parent, step, _llm=llm):
            scheduler.calls += 1
            return _llm(parent, step)
    controller = CheckpointedGenerationController(
        database=db,
        rng=rng,
        budget=budget,
        propose=propose,
        evaluate=evaluator or MockEvaluator(),
        seeds=SEEDS,
        checkpoint_path=checkpoint_path or controller_checkpoint_path(run_dir),
        max_generations=GENERATIONS,
        proposals_per_generation=PER_GENERATION,
        worker_count=2,
        run_identity={"problem": "fictional-controller"},
        scheduler=scheduler,
        resume_from=resume_from,
    )
    return controller, db, budget, rng, run_dir, config


def _archive_view(db: ProgramDatabase) -> dict:
    return {
        "state": db.archive_state_snapshot(),
        "programs": [
            (p.id, p.code, p.fitness, p.parent_id, p.generation, p.metrics)
            for p in db.all_programs()
        ],
        "best": db.best().id,
    }


def _verified(config: Config, run_dir: Path) -> str:
    engine = ArchiveEventReplayEngine(config, metric_order=["score"])
    return engine.replay_run_dir(run_dir)["status"]


@pytest.fixture
def baseline(tmp_path):
    evaluator = MockEvaluator()
    llm = MockLLM()
    controller, db, budget, rng, run_dir, config = _controller(
        tmp_path, "baseline", llm=llm, evaluator=evaluator
    )
    report = controller.run()
    return {
        "report": report,
        "archive": _archive_view(db),
        "counters": budget.consumed_counters(),
        "rng": serialize_rng_state(rng),
        "llm_calls": len(llm.calls),
        "evaluations": len(evaluator.calls),
        "verified": _verified(config, run_dir),
    }


def _plus_lost_llm_call(counters: dict) -> dict:
    expected = dict(counters)
    expected["llm_calls"] += 1
    expected["llm_provider_attempts"] += 1
    by_role = dict(expected["llm_provider_attempts_by_role"])
    by_role["mutation"] = by_role.get("mutation", 0) + 1
    expected["llm_provider_attempts_by_role"] = by_role
    return expected


def _crash_then_resume(tmp_path, *, llm=None, evaluator=None, scheduler_pair=None):
    crashed_eval = evaluator or MockEvaluator()
    controller, _db, _budget, _rng, crashed_dir, _config_ = _controller(
        tmp_path,
        "crashed",
        llm=llm,
        evaluator=crashed_eval,
        scheduler=None if scheduler_pair is None else scheduler_pair[0],
    )
    with pytest.raises(SimulatedCrash):
        controller.run()
    checkpoint = load_controller_checkpoint(
        controller_checkpoint_path(crashed_dir), run_fingerprint=controller.run_fingerprint
    )
    resumed_llm = MockLLM()
    resumed_eval = MockEvaluator()
    resumed, db, budget, rng, run_dir, config = _controller(
        tmp_path,
        "resumed",
        llm=resumed_llm,
        evaluator=resumed_eval,
        resume_from=checkpoint,
        scheduler=None if scheduler_pair is None else scheduler_pair[1],
    )
    report = resumed.run()
    return {
        "checkpoint": checkpoint,
        "report": report,
        "archive": _archive_view(db),
        "counters": budget.consumed_counters(),
        "rng": serialize_rng_state(rng),
        "crashed_evaluations": len(crashed_eval.calls),
        "resumed_evaluations": len(resumed_eval.calls),
        "resumed_llm_calls": resumed_llm.calls,
        "verified": _verified(config, run_dir),
        "budget": budget,
    }


# --------------------------------------------------------- end-to-end resume


@pytest.mark.parametrize("crash_step", [1, 3, 5, 10])
def test_interrupted_and_resumed_run_matches_uninterrupted_archive(
    tmp_path, baseline, crash_step
):
    outcome = _crash_then_resume(tmp_path, llm=MockLLM(crash_at_step=crash_step))

    assert outcome["archive"] == baseline["archive"]
    # The call that raised reached propose; its durable intent charged it.
    assert outcome["counters"] == _plus_lost_llm_call(baseline["counters"])
    assert outcome["rng"] == baseline["rng"]
    assert outcome["report"].resumed is True
    assert outcome["report"].steps_completed == TOTAL_STEPS
    assert outcome["report"].generations_completed == GENERATIONS
    assert outcome["report"].archive_state_sha256 == baseline["report"].archive_state_sha256
    # The resumed run asks the LLM only for steps the interrupted run never finished.
    assert outcome["resumed_llm_calls"] == list(range(crash_step, TOTAL_STEPS))
    # Nothing is evaluated twice across the interrupted and resumed processes.
    assert (
        outcome["crashed_evaluations"] + outcome["resumed_evaluations"]
        == baseline["evaluations"]
    )
    assert outcome["resumed_evaluations"] == outcome["report"].evaluations_run
    # The resumed run directory still replays to its persisted archive state.
    assert baseline["verified"] == "verified"
    assert outcome["verified"] == "verified"


def test_checkpoint_restores_exact_pending_queue_rng_and_budget(tmp_path):
    crash_step = 5  # generation 2, third proposal: steps 3 and 4 are in flight
    controller, _db, budget, rng, run_dir, config = _controller(
        tmp_path, "crashed", llm=MockLLM(crash_at_step=crash_step)
    )
    with pytest.raises(SimulatedCrash):
        controller.run()
    path = controller_checkpoint_path(run_dir)
    assert path.parent.name == "checkpoints"
    assert not [p for p in path.parent.iterdir() if p.name != path.name]
    checkpoint = load_controller_checkpoint(path)

    assert checkpoint.cursor.next_step == crash_step
    assert checkpoint.cursor.generations_completed == 1
    assert [item.step for item in checkpoint.pending] == [3, 4]
    proposals = [e for e in checkpoint.journal if e["kind"] == cc.JOURNAL_PROPOSAL]
    assert [item.candidate_id for item in checkpoint.pending] == [
        e["candidate_id"] for e in proposals[3:5]
    ]
    assert all(item.generation == 2 for item in checkpoint.pending)
    # The intent for the crashed step was journaled (and charged) before
    # propose raised.
    assert checkpoint.budget_counters["llm_calls"] == crash_step + 1
    assert checkpoint.budget_counters["seed_evaluations"] == len(SEEDS)
    assert checkpoint.budget_counters["candidate_evaluations"] == 3
    assert checkpoint.budget_counters["generations_completed"] == 1

    # The loop seam rebuilds the exact RNG state and budget counters.
    restored_rng, rng_status, restored_budget, scheduler_status = (
        restore_run_state_from_controller_checkpoint(config, checkpoint)
    )
    assert rng_status == "snapshot_restored_into_evolve"
    assert scheduler_status == "snapshot_persisted_restore_not_wired_into_evolve"
    assert restored_rng.getstate() == checkpoint.rng_state_tuple()
    assert restored_budget.consumed_counters() == checkpoint.budget_counters
    assert (
        restored_budget.snapshot()["wall_clock"]["resume_segments"][0]["kind"]
        == "initial_process"
    )


class WaitingLLM(MockLLM):
    """Crashes at ``crash_at_step`` only after the evaluator finished ``wait_for`` calls."""

    def __init__(self, crash_at_step: int, evaluator: MockEvaluator, wait_for: int) -> None:
        super().__init__(crash_at_step)
        self.evaluator = evaluator
        self.wait_for = wait_for

    def __call__(self, parent, step: int) -> CandidateWorkspace:
        if step == self.crash_at_step:
            assert self.evaluator.reached.wait(5.0), "pending evaluations never finished"
        return super().__call__(parent, step)


class CountingEvaluator(MockEvaluator):
    def __init__(self, target: int) -> None:
        super().__init__()
        self.target = target
        self.reached = threading.Event()

    def __call__(self, workspace, diff_error):
        result = super().__call__(workspace, diff_error)
        if len(self.calls) >= self.target:
            self.reached.set()
        return result


def test_finished_pending_evaluations_are_reused_not_rerun(tmp_path, baseline):
    # Steps 3 and 4 are in flight and both finish before the crash at step 5:
    # 2 seeds + 3 first-generation candidates + 2 pending = 7 evaluations.
    evaluator = CountingEvaluator(target=7)
    llm = WaitingLLM(5, evaluator, wait_for=7)
    outcome = _crash_then_resume(tmp_path, llm=llm, evaluator=evaluator)

    assert [item.result is not None for item in outcome["checkpoint"].pending] == [True, True]
    assert outcome["report"].evaluations_reused == 2
    assert outcome["crashed_evaluations"] == 7
    assert outcome["crashed_evaluations"] + outcome["resumed_evaluations"] == baseline["evaluations"]
    assert outcome["archive"] == baseline["archive"]
    assert outcome["counters"] == _plus_lost_llm_call(baseline["counters"])
    assert outcome["verified"] == "verified"


def test_resume_after_interrupted_evaluation_reevaluates_only_unfinished(
    tmp_path, baseline
):
    # The first evaluation of the second generation's first candidate is cut short.
    first_gen2_code = None
    probe, probe_db, *_ = _controller(tmp_path, "probe")
    probe.run()
    for program in probe_db.all_programs():
        if program.generation == 2:
            first_gen2_code = program.code
            break
    assert first_gen2_code is not None

    outcome = _crash_then_resume(
        tmp_path, evaluator=MockEvaluator(crash_on_code_prefix=first_gen2_code)
    )

    assert outcome["archive"] == baseline["archive"]
    # The interrupted evaluation reached the evaluator without a recorded
    # result: resume charges it as one lost (consumed) evaluation.
    expected = dict(baseline["counters"])
    expected["evaluations"] += 1
    expected["candidate_evaluations"] += 1
    assert outcome["counters"] == expected
    assert outcome["report"].uncertain_evaluations_charged == 1
    assert outcome["verified"] == "verified"
    # Only the interrupted evaluation runs again.
    assert (
        outcome["crashed_evaluations"] + outcome["resumed_evaluations"]
        == baseline["evaluations"] + 1
    )


def test_scheduler_state_is_checkpointed_and_restored(tmp_path):
    baseline_scheduler = FakeScheduler()
    controller, *_ = _controller(tmp_path, "baseline", scheduler=baseline_scheduler)
    controller.run()

    crashed_scheduler, resumed_scheduler = FakeScheduler(), FakeScheduler()
    outcome = _crash_then_resume(
        tmp_path,
        llm=MockLLM(crash_at_step=7),
        scheduler_pair=(crashed_scheduler, resumed_scheduler),
    )
    assert outcome["checkpoint"].scheduler_state == {"calls": 7}
    assert resumed_scheduler.calls == baseline_scheduler.calls == TOTAL_STEPS


def test_resumed_budget_carries_prior_wall_clock_segment(tmp_path):
    outcome = _crash_then_resume(tmp_path, llm=MockLLM(crash_at_step=4))
    segments = outcome["budget"].snapshot()["wall_clock"]["resume_segments"]
    assert [segment["kind"] for segment in segments] == [
        "initial_process",
        "resumed_process",
    ]


def test_resuming_a_completed_checkpoint_does_no_new_work(tmp_path, baseline):
    controller, _db, _budget, _rng, run_dir, _config_ = _controller(tmp_path, "done")
    controller.run()
    checkpoint = load_controller_checkpoint(controller_checkpoint_path(run_dir))
    llm, evaluator = MockLLM(), MockEvaluator()
    resumed, db, *_ = _controller(
        tmp_path, "again", llm=llm, evaluator=evaluator, resume_from=checkpoint
    )
    report = resumed.run()
    assert llm.calls == [] and evaluator.calls == []
    assert report.replayed_event_count == len(checkpoint.journal)
    assert _archive_view(db) == baseline["archive"]


# ------------------------------------------------------- fail-closed loading


@pytest.fixture
def checkpoint_file(tmp_path):
    controller, _db, _budget, _rng, run_dir, _config_ = _controller(
        tmp_path, "source", llm=MockLLM(crash_at_step=5)
    )
    with pytest.raises(SimulatedCrash):
        controller.run()
    return controller_checkpoint_path(run_dir), controller.run_fingerprint


def _rewrite(path: Path, mutate, *, fix_digest: bool) -> None:
    record = json.loads(path.read_text(encoding="utf-8"))
    mutate(record)
    if fix_digest:
        record["payload_sha256"] = cc._sha256_json(record["payload"])
    path.write_text(json.dumps(record), encoding="utf-8")


def test_missing_checkpoint_is_a_typed_error(tmp_path):
    with pytest.raises(ControllerCheckpointMissingError) as info:
        load_controller_checkpoint(tmp_path / "nope" / "controller_checkpoint.json")
    assert info.value.code == "missing_checkpoint"


@pytest.mark.parametrize(
    "text, code",
    [
        ("{not json", "invalid_json"),
        ('{"schema": 1, "schema": 2}', "invalid_json"),
        ('{"x": NaN}', "invalid_json"),
        ("[]", "malformed_checkpoint"),
        ('{"schema": "libreevolve.controller_checkpoint.v0"}', "unsupported_schema"),
    ],
)
def test_unreadable_checkpoint_fails_closed(tmp_path, text, code):
    path = tmp_path / "controller_checkpoint.json"
    path.write_text(text, encoding="utf-8")
    with pytest.raises(ControllerCheckpointCorruptError) as info:
        load_controller_checkpoint(path)
    assert info.value.code == code


def test_tampered_payload_fails_digest_check(checkpoint_file):
    path, _ = checkpoint_file

    def mutate(record):
        record["payload"]["cursor"]["next_step"] = 0

    _rewrite(path, mutate, fix_digest=False)
    with pytest.raises(ControllerCheckpointCorruptError) as info:
        load_controller_checkpoint(path)
    assert info.value.code == "payload_digest_mismatch"


@pytest.mark.parametrize(
    "mutate",
    [
        lambda r: r["payload"]["journal"].remove(
            [e for e in r["payload"]["journal"] if e["kind"] == "proposal"][-1]
        ),
        lambda r: r["payload"]["pending"].reverse(),
        lambda r: r["payload"]["pending"][0]["workspace"]["files"].update({"main.py": "y = 1\n"}),
        lambda r: r["payload"]["cursor"].update({"seeds_completed": 1}),
    ],
    ids=["dropped_event", "reordered_pending", "edited_pending", "cursor_drift"],
)
def test_inconsistent_checkpoint_with_valid_digest_fails_closed(checkpoint_file, mutate):
    path, _ = checkpoint_file
    _rewrite(path, mutate, fix_digest=True)
    with pytest.raises(ControllerCheckpointCorruptError) as info:
        load_controller_checkpoint(path)
    assert info.value.code == "journal_inconsistent"


@pytest.mark.parametrize(
    "mutate",
    [
        lambda r: r["payload"]["rng"]["internal_state"].__setitem__(0, 1),
        lambda r: r["payload"]["rng"].update({"schema": "numpy.pcg64"}),
        lambda r: r["payload"].update({"extra": 1}),
        lambda r: r["payload"]["journal"][0].update({"result": {"fitness": 1.0}}),
    ],
    ids=["rng_digest", "rng_schema", "extra_field", "bad_result"],
)
def test_malformed_payload_with_valid_digest_fails_closed(checkpoint_file, mutate):
    path, _ = checkpoint_file
    _rewrite(path, mutate, fix_digest=True)
    with pytest.raises(ControllerCheckpointCorruptError):
        load_controller_checkpoint(path)


def test_checkpoint_from_another_run_is_rejected(tmp_path, checkpoint_file):
    path, fingerprint = checkpoint_file
    with pytest.raises(ControllerCheckpointMismatchError) as info:
        load_controller_checkpoint(path, run_fingerprint="0" * 64)
    assert info.value.code == "run_fingerprint_mismatch"

    checkpoint = load_controller_checkpoint(path, run_fingerprint=fingerprint)
    other, *_ = _controller(tmp_path, "other-seed", seed=SEED + 1, resume_from=checkpoint)
    with pytest.raises(ControllerCheckpointMismatchError) as info:
        other.run()
    assert info.value.code == "run_fingerprint_mismatch"


def test_replay_divergence_is_detected(tmp_path, checkpoint_file):
    path, _ = checkpoint_file
    checkpoint = load_controller_checkpoint(path)
    resumed, db, *_ = _controller(tmp_path, "diverged", resume_from=checkpoint)
    # A database that samples differently makes the replayed parents diverge.
    original_sample = db.sample
    db.sample = lambda strategy="exploit": original_sample(
        "explore" if strategy == "exploit" else "exploit"
    )
    with pytest.raises(ControllerCheckpointMismatchError) as info:
        resumed.run()
    assert info.value.code in {"replay_diverged", "rng_mismatch"}


def test_replayed_budget_counter_mismatch_is_detected(tmp_path, checkpoint_file):
    path, _ = checkpoint_file
    checkpoint = load_controller_checkpoint(path)
    tampered = ControllerCheckpoint(
        run_fingerprint=checkpoint.run_fingerprint,
        cursor=checkpoint.cursor,
        journal=checkpoint.journal,
        pending=checkpoint.pending,
        rng_state=checkpoint.rng_state,
        budget_snapshot=checkpoint.budget_snapshot,
        budget_counters={**checkpoint.budget_counters, "llm_calls": 99},
        scheduler_state=None,
    )
    resumed, *_ = _controller(tmp_path, "counters", resume_from=tampered)
    with pytest.raises(ControllerCheckpointMismatchError) as info:
        resumed.run()
    assert info.value.code == "budget_mismatch"


# ------------------------------------------------------------- atomic writer


def test_failed_replace_keeps_previous_checkpoint(tmp_path, checkpoint_file, monkeypatch):
    path, _ = checkpoint_file
    before = path.read_bytes()
    checkpoint = load_controller_checkpoint(path)
    newer = ControllerCheckpoint(
        run_fingerprint=checkpoint.run_fingerprint,
        cursor=checkpoint.cursor,
        journal=checkpoint.journal,
        pending=checkpoint.pending,
        rng_state=serialize_rng_state(random.Random(1)),
        budget_snapshot=checkpoint.budget_snapshot,
        budget_counters=checkpoint.budget_counters,
    )

    def failing_replace(src, dst):
        raise OSError("simulated replace failure")

    monkeypatch.setattr(os, "replace", failing_replace)
    with pytest.raises(OSError):
        write_controller_checkpoint(path, newer)
    monkeypatch.undo()
    assert path.read_bytes() == before
    assert sorted(p.name for p in path.parent.iterdir()) == [path.name]


def test_checkpoint_record_round_trips(checkpoint_file, tmp_path):
    path, _ = checkpoint_file
    checkpoint = load_controller_checkpoint(path)
    record = checkpoint.to_record()
    assert record["schema"] == CONTROLLER_CHECKPOINT_SCHEMA
    # EvaluationResult compares by identity, so compare canonical records.
    assert ControllerCheckpoint.from_record(record).to_record() == record
    copy_path = write_controller_checkpoint(tmp_path / "copy" / "c.json", checkpoint)
    assert load_controller_checkpoint(copy_path).to_record() == record


def test_cursor_rejects_impossible_positions():
    with pytest.raises(ValueError):
        ControllerCursor(2, 3, 0, 6, 3, 0)
    with pytest.raises(ValueError):
        ControllerCursor(0, 0, 7, 6, 3, 0)
    with pytest.raises(ValueError):
        ControllerCursor(0, 0, 2, 6, 3, 1)
    with pytest.raises(ValueError):
        ControllerCursor(0, 0, 0, 5, 3, 0)
    cursor = ControllerCursor(0, 0, 4, 6, 3, 1)
    assert (cursor.generation, cursor.proposal_index) == (1, 1)


def test_interruption_preserves_original_exception_when_write_fails(tmp_path, monkeypatch):
    llm = MockLLM(crash_at_step=2)
    controller, *_ = _controller(tmp_path, "write-fails", llm=llm)
    real_write = cc.write_controller_checkpoint

    def flaky_write(path, checkpoint):
        if 2 in llm.calls:  # only the write after the interruption fails
            raise OSError("disk full")
        return real_write(path, checkpoint)

    monkeypatch.setattr(cc, "write_controller_checkpoint", flaky_write)
    with pytest.raises(SimulatedCrash) as info:
        controller.run()
    assert any("checkpoint write failed" in note for note in getattr(info.value, "__notes__", []))


# ------------------------------------------------------------- budget seams


def test_budget_consumed_counters_exclude_wall_clock(tmp_path):
    budget = RunBudget.from_config(_config(tmp_path, "budget"))
    budget.record_llm_call()
    counters = budget.consumed_counters()
    assert "runtime_seconds" not in counters
    assert counters["llm_calls"] == 1
    assert set(counters) | {"runtime_seconds"} == set(budget.snapshot()["consumed"])


def test_budget_resume_requires_matching_counters_and_limits(tmp_path):
    config = _config(tmp_path, "budget")
    source = RunBudget.from_config(config)
    source.record_llm_call()
    source.prior_runtime_seconds = 12.5
    snapshot = source.snapshot()

    target = RunBudget.from_config(config)
    with pytest.raises(BudgetSnapshotError):
        target.resume_from_checkpoint_snapshot(snapshot)
    target.record_llm_call()
    target.resume_from_checkpoint_snapshot(snapshot)
    assert target.snapshot()["consumed"]["runtime_seconds"] >= 12.5
    assert target.snapshot()["wall_clock"]["started_at"] == snapshot["wall_clock"]["started_at"]

    other = RunBudget.from_config(_config(tmp_path, "budget", max_generations=GENERATIONS + 1))
    other.record_llm_call()
    with pytest.raises(BudgetSnapshotError):
        other.resume_from_checkpoint_snapshot(snapshot)


def test_evolve_checkpoint_and_resume_are_off_by_default():
    # evolve() checkpoints and resumes only when asked (#252); defaults are unchanged.
    parameters = inspect.signature(evolve).parameters
    assert parameters["controller_checkpoint"].default is False
    assert parameters["resume_from"].default is None
    assert parameters["controller_checkpoint"].kind is inspect.Parameter.KEYWORD_ONLY
    assert parameters["resume_from"].kind is inspect.Parameter.KEYWORD_ONLY


def test_restore_seam_rejects_non_checkpoint(tmp_path):
    with pytest.raises(TypeError):
        restore_run_state_from_controller_checkpoint(_config(tmp_path, "x"), {"rng": {}})
