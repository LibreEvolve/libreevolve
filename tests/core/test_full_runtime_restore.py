"""Offline tests for validating and planning a runtime restore from a saved run.

Runs are produced by the real ``CheckpointedGenerationController`` and
``ProgramDatabase`` with a deterministic in-process proposal function and a
pure scoring evaluator: no network, model or subprocess calls.
"""

from __future__ import annotations

import json
from pathlib import Path
import random
import threading

import pytest

from libreevolve.core.archive_event_replay import ArchiveEventReplayEngine
from libreevolve.core.budget import RunBudget
from libreevolve.core.candidate import CandidateWorkspace
from libreevolve.core.config import Config
from libreevolve.core.controller_checkpoint import (
    CheckpointedGenerationController,
    controller_checkpoint_path,
    serialize_rng_state,
)
from libreevolve.core.database import ProgramDatabase
from libreevolve.core.evaluator import EvaluationResult, EvaluationStageResult
from libreevolve.core.provenance import problem_provenance
from libreevolve.core import runtime_restore as rr
from libreevolve.core.runtime_restore import (
    KIND_INCOMPATIBLE,
    KIND_TAMPERED,
    RuntimeRestoreIncompatibleError,
    RuntimeRestoreTamperError,
    plan_runtime_restore,
)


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
SEEDS = [CandidateWorkspace.from_code(f"x = {value}\n") for value in (11, 42)]


class SimulatedCrash(BaseException):
    """Stands in for a process interruption (not an ``Exception``)."""


class MockLLM:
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
    def __init__(self) -> None:
        self.calls: list[str] = []
        self._lock = threading.Lock()

    def __call__(self, workspace: CandidateWorkspace, diff_error: object) -> EvaluationResult:
        with self._lock:
            self.calls.append(workspace.code)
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
    def __init__(self) -> None:
        self.calls = 0

    def scheduler_state(self) -> dict:
        return {"calls": self.calls}

    def restore_scheduler_state(self, state: object) -> None:
        assert isinstance(state, dict)
        self.calls = state["calls"]


def _problem_dir(tmp_path: Path) -> Path:
    problem = tmp_path / "problem"
    (problem / "held_out").mkdir(parents=True)
    (problem / "evaluate.py").write_bytes(b"def evaluate(path):\n    return {}\n")
    (problem / "task.md").write_bytes(b"Maximize the fictional score.\n")
    (problem / "held_out" / "cases.json").write_bytes(b'{"case": "fictional held-out"}\n')
    return problem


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
        # One provider attempt is charged per proposal by the controller's
        # hard-cap accounting; keep it from stopping the run before the crash.
        "max_llm_provider_attempts": 100,
    }
    values.update(overrides)
    return Config(**values)


def _controller(tmp_path, problem, name, *, llm, scheduler=None, resume_from=None):
    config = _config(tmp_path, name)
    run_dir = (Path(config.log_dir) / config.problem_name).resolve()
    rng = random.Random(config.seed)
    db = ProgramDatabase(
        config,
        objective_schema=OBJECTIVE_SCHEMA,
        rng=rng,
        run_provenance={"problem": problem_provenance(problem, generated_roots=[run_dir])},
    )
    budget = RunBudget.from_config(config)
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
        evaluate=MockEvaluator(),
        seeds=SEEDS,
        checkpoint_path=controller_checkpoint_path(run_dir),
        max_generations=GENERATIONS,
        proposals_per_generation=PER_GENERATION,
        worker_count=2,
        run_identity={"problem": "fictional-runtime-restore"},
        scheduler=scheduler,
        resume_from=resume_from,
    )
    return controller, db, budget, rng, run_dir, config


def _record_abort_runtime(db: ProgramDatabase, budget: RunBudget) -> None:
    """What evolve's abort path persists: archive evidence and the budget snapshot."""

    snapshot = budget.snapshot()
    db.update_manifest_runtime(
        {
            "status": "aborted",
            **snapshot,
            "stop_reason": "aborted",
            "history": {
                "archive_state": db.archive_state_snapshot(),
                "archive_admission_stream_commitment": db.admission_stream_commitment(),
            },
        }
    )


@pytest.fixture
def crashed(tmp_path):
    problem = _problem_dir(tmp_path)
    scheduler = FakeScheduler()
    controller, db, budget, rng, run_dir, config = _controller(
        tmp_path, problem, "crashed", llm=MockLLM(crash_at_step=5), scheduler=scheduler
    )
    with pytest.raises(SimulatedCrash):
        controller.run()
    _record_abort_runtime(db, budget)
    return {
        "problem": problem,
        "run_dir": run_dir,
        "config": config,
        "controller": controller,
        "budget": budget,
        "db": db,
        "tmp_path": tmp_path,
    }


def _plan(crashed, **overrides):
    kwargs = {
        "objective_schema": OBJECTIVE_SCHEMA,
        "problem_dir": crashed["problem"],
    }
    config = overrides.pop("config", crashed["config"])
    kwargs.update(overrides)
    return plan_runtime_restore(crashed["run_dir"], config, **kwargs)


def _manifest_path(crashed) -> Path:
    return crashed["run_dir"] / "manifest.json"


def _edit_manifest(crashed, edit) -> None:
    path = _manifest_path(crashed)
    manifest = json.loads(path.read_text(encoding="utf-8"))
    edit(manifest)
    path.write_text(json.dumps(manifest), encoding="utf-8")


def _corrupt_checkpoint(crashed) -> None:
    path = controller_checkpoint_path(crashed["run_dir"])
    record = json.loads(path.read_text(encoding="utf-8"))
    record["payload"]["budget"]["counters"]["evaluations"] += 7
    path.write_text(json.dumps(record), encoding="utf-8")


# --------------------------------------------------------------- happy path


def test_plan_restores_checkpoint_archive_rng_scheduler_and_budget(crashed):
    plan = _plan(crashed)
    checkpoint = plan.checkpoint

    assert checkpoint is not None
    assert checkpoint.run_fingerprint == crashed["controller"].run_fingerprint
    assert plan.archive_replay["status"] == "verified"
    assert plan.rng_source == rr.RNG_SOURCE_CHECKPOINT
    assert serialize_rng_state(plan.restore_rng(crashed["config"]))["sha256"] == (
        checkpoint.rng_state["sha256"]
    )
    scheduler = FakeScheduler()
    assert plan.restore_scheduler(scheduler) is True
    assert scheduler.calls == checkpoint.scheduler_state["calls"]

    budget = plan.budget.budget
    assert set(plan.budget.sources) == {rr.BUDGET_SOURCE_CHECKPOINT, rr.BUDGET_SOURCE_MANIFEST}
    # The manifest snapshot was taken after the checkpoint, so it is the authority
    # for work done since the checkpoint.
    assert budget.consumed_counters() == crashed["budget"].consumed_counters()
    assert budget.evaluations == crashed["budget"].evaluations
    assert budget.llm_calls == crashed["budget"].llm_calls
    assert budget.prior_runtime_seconds >= checkpoint.budget_snapshot["consumed"]["runtime_seconds"]
    assert len(plan.budget.prior_resume_segments) == 1
    assert plan.budget.prior_resume_segments[0]["kind"] == "initial_process"
    resumed_snapshot = budget.snapshot()
    assert [s["kind"] for s in resumed_snapshot["wall_clock"]["resume_segments"]] == [
        "initial_process",
        "resumed_process",
    ]
    assert plan.budget.headroom["max_evaluations"] == (
        100
        - budget.evaluations
        - plan.budget.uncertain_evaluations
        - plan.budget.pending_resubmissions
    )
    record = plan.to_record()
    assert record["schema"] == rr.RUNTIME_RESTORE_PLAN_SCHEMA
    json.dumps(record, allow_nan=False)


def test_resumed_controller_from_plan_matches_uninterrupted_archive(tmp_path, crashed):
    baseline, base_db, base_budget, _rng, base_dir, base_config = _controller(
        tmp_path, crashed["problem"], "baseline", llm=MockLLM()
    )
    baseline.run()

    plan = _plan(crashed)
    resumed, db, budget, _rng, run_dir, config = _controller(
        tmp_path,
        crashed["problem"],
        "resumed",
        llm=MockLLM(),
        scheduler=FakeScheduler(),
        resume_from=plan.checkpoint,
    )
    resumed.run()

    assert db.archive_state_snapshot() == base_db.archive_state_snapshot()
    # The step-5 proposal's intent was checkpointed before the crash, so it is
    # charged as one LLM call; everything else matches the uninterrupted run.
    extra_calls = plan.budget.open_proposal_intents
    assert extra_calls == 1
    expected = base_budget.consumed_counters()
    expected["llm_calls"] += extra_calls
    expected["llm_provider_attempts"] += extra_calls
    if extra_calls:
        expected["llm_provider_attempts_by_role"]["mutation"] += extra_calls
    assert budget.consumed_counters() == expected
    engine = ArchiveEventReplayEngine(config, metric_order=["score"])
    assert engine.replay_run_dir(run_dir)["status"] == "verified"


def test_compatibility_identity_is_stable_and_excludes_held_out(crashed):
    first = _plan(crashed).identity.to_record()
    (crashed["problem"] / "held_out" / "cases.json").write_bytes(b'{"case": "changed"}\n')
    (crashed["problem"] / "held_out" / "extra.json").write_bytes(b"{}\n")
    second = _plan(crashed).identity.to_record()

    assert first == second
    assert first["backend_count"] == len(crashed["config"].backends)


def test_codex_scratch_workspace_is_not_problem_identity(crashed):
    from libreevolve.alpha import _CODEX_CWD_NAME

    assert rr.CODEX_WORKSPACE_DIRNAME == _CODEX_CWD_NAME
    first = _plan(crashed).identity.to_record()
    scratch = crashed["problem"] / _CODEX_CWD_NAME
    scratch.mkdir()
    (scratch / "session.log").write_bytes(b"fictional provider scratch output\n")
    assert _plan(crashed).identity.to_record() == first


# --------------------------------------------- compatibility before restore


def test_problem_hash_mismatch_is_reported_before_checkpoint_is_read(crashed):
    (crashed["problem"] / "evaluate.py").write_bytes(b"def evaluate(path):\n    return 1\n")
    _corrupt_checkpoint(crashed)

    with pytest.raises(RuntimeRestoreIncompatibleError) as info:
        _plan(crashed)
    assert info.value.code == "problem_hash_mismatch"
    assert info.value.kind == KIND_INCOMPATIBLE


def test_metric_schema_mismatch_is_reported_before_checkpoint_is_read(crashed):
    _corrupt_checkpoint(crashed)
    schema = json.loads(json.dumps(OBJECTIVE_SCHEMA))
    schema["metrics"][0]["direction"] = "minimize"

    with pytest.raises(RuntimeRestoreIncompatibleError) as info:
        _plan(crashed, objective_schema=schema)
    assert info.value.code == "metric_schema_mismatch"
    assert info.value.expected == ["score"]


def test_backend_count_mismatch_is_reported_before_checkpoint_is_read(crashed):
    _corrupt_checkpoint(crashed)
    backends = list(crashed["config"].backends)
    config = _config(crashed["tmp_path"], "crashed", backends=backends + backends)

    with pytest.raises(RuntimeRestoreIncompatibleError) as info:
        _plan(crashed, config=config)
    assert info.value.code == "backend_count_mismatch"
    assert info.value.expected == len(backends)
    assert info.value.actual == 2 * len(backends)


def test_seed_mismatch_is_incompatible(crashed):
    config = _config(crashed["tmp_path"], "crashed", seed=SEED + 1)
    with pytest.raises(RuntimeRestoreIncompatibleError) as info:
        _plan(crashed, config=config)
    assert info.value.code == "seed_mismatch"


def test_budget_limit_change_is_incompatible(crashed):
    _corrupt_checkpoint(crashed)
    config = _config(crashed["tmp_path"], "crashed", max_evaluations=500)
    with pytest.raises(RuntimeRestoreIncompatibleError) as info:
        _plan(crashed, config=config)
    assert info.value.code == "budget_limits_mismatch"
    assert info.value.expected == {"max_evaluations": 100}
    assert info.value.actual == {"max_evaluations": 500}


# ------------------------------------------------------------ fail closed


def test_missing_manifest_fails_closed(crashed):
    _manifest_path(crashed).unlink()
    with pytest.raises(RuntimeRestoreTamperError) as info:
        _plan(crashed)
    assert info.value.code == "manifest_missing"


def test_manifest_with_duplicate_names_is_rejected(crashed):
    path = _manifest_path(crashed)
    text = path.read_text(encoding="utf-8")
    path.write_text('{"config": {}, ' + text.lstrip()[1:], encoding="utf-8")
    with pytest.raises(RuntimeRestoreTamperError) as info:
        _plan(crashed)
    assert info.value.code == "manifest_malformed"


def test_edited_problem_file_list_is_detected_as_tampering(crashed):
    def edit(manifest):
        manifest["provenance"]["problem"]["files"][0]["sha256"] = "0" * 64

    _edit_manifest(crashed, edit)
    with pytest.raises(RuntimeRestoreTamperError) as info:
        _plan(crashed)
    assert info.value.code == "problem_identity_digest_mismatch"


def test_manifest_without_problem_provenance_cannot_resume(crashed):
    _edit_manifest(crashed, lambda manifest: manifest["provenance"].pop("problem"))
    with pytest.raises(RuntimeRestoreTamperError) as info:
        _plan(crashed)
    assert info.value.code == "problem_identity_unrecorded"


def test_held_out_metric_in_manifest_is_rejected(crashed):
    def edit(manifest):
        manifest["problem"]["objective_schema"]["metrics"][0]["name"] = "held_out_score"

    _edit_manifest(crashed, edit)
    with pytest.raises(RuntimeRestoreTamperError) as info:
        _plan(crashed)
    assert info.value.code == "held_out_metric_in_manifest"


def test_tampered_checkpoint_fails_closed(crashed):
    _corrupt_checkpoint(crashed)
    with pytest.raises(RuntimeRestoreTamperError) as info:
        _plan(crashed)
    assert info.value.code == "checkpoint_payload_digest_mismatch"


def test_v1_checkpoint_fails_closed(crashed):
    path = controller_checkpoint_path(crashed["run_dir"])
    record = json.loads(path.read_text(encoding="utf-8"))
    record["schema"] = "libreevolve.controller_checkpoint.v1"
    path.write_text(json.dumps(record), encoding="utf-8")
    with pytest.raises(RuntimeRestoreTamperError) as info:
        _plan(crashed)
    assert info.value.code == "checkpoint_unsupported_schema"


def test_checkpoint_named_by_manifest_must_exist(crashed):
    _edit_manifest(
        crashed,
        lambda manifest: manifest["runtime"].__setitem__(
            "controller_checkpoint",
            {"run_fingerprint": crashed["controller"].run_fingerprint},
        ),
    )
    controller_checkpoint_path(crashed["run_dir"]).unlink()
    with pytest.raises(RuntimeRestoreTamperError) as info:
        _plan(crashed)
    assert info.value.code == "checkpoint_missing"


def test_checkpoint_from_another_run_is_rejected(crashed):
    _edit_manifest(
        crashed,
        lambda manifest: manifest["runtime"].__setitem__(
            "controller_checkpoint", {"run_fingerprint": "a" * 64}
        ),
    )
    with pytest.raises(RuntimeRestoreTamperError) as info:
        _plan(crashed)
    assert info.value.code == "checkpoint_fingerprint_mismatch"


def test_edited_history_fails_archive_replay(crashed):
    path = crashed["run_dir"] / "history.jsonl"
    lines = path.read_text(encoding="utf-8").splitlines()
    record = json.loads(lines[-1])
    record["fitness"] = 0.999
    record["metrics"] = {"score": 0.999}
    lines[-1] = json.dumps(record)
    path.write_bytes(("\n".join(lines) + "\n").encode("utf-8"))
    with pytest.raises(RuntimeRestoreTamperError) as info:
        _plan(crashed)
    assert info.value.code.startswith("archive_")


def test_manifest_without_archive_evidence_is_unverified(crashed):
    _edit_manifest(crashed, lambda manifest: manifest["runtime"].pop("history"))
    with pytest.raises(RuntimeRestoreTamperError) as info:
        _plan(crashed)
    assert info.value.code == "archive_unverified"


def test_diagnostic_is_strict_json_with_remedy(crashed):
    (crashed["problem"] / "task.md").write_bytes(b"Changed.\n")
    with pytest.raises(RuntimeRestoreIncompatibleError) as info:
        _plan(crashed)
    diagnostic = info.value.diagnostic()
    json.dumps(diagnostic, allow_nan=False)
    assert diagnostic["schema"] == rr.RUNTIME_RESTORE_DIAGNOSTIC_SCHEMA
    assert diagnostic["kind"] == KIND_INCOMPATIBLE
    assert diagnostic["code"] == "problem_hash_mismatch"
    assert "same problem directory" in diagnostic["remedy"]
    assert diagnostic["message"] in str(info.value)


# ------------------------------------------------------------------ budget


def _checkpoint(crashed):
    return _plan(crashed).checkpoint


def test_counters_after_checkpoint_stay_charged(crashed):
    checkpoint = _checkpoint(crashed)
    later = json.loads(json.dumps(checkpoint.budget_snapshot))
    later["consumed"]["evaluations"] += 2
    later["consumed"]["candidate_evaluations"] += 2
    later["consumed"]["llm_calls"] += 1
    later["consumed"]["runtime_seconds"] += 5.0
    later["wall_clock"]["updated_at"] = "9999-12-31T00:00:00Z"
    for segment in later["wall_clock"]["resume_segments"]:
        segment["updated_at"] = "9999-12-31T00:00:00Z"

    applied = rr.pre_apply_budget(
        crashed["config"], manifest_snapshot=later, checkpoint=checkpoint
    )
    base = checkpoint.budget_snapshot["consumed"]
    assert applied.budget.evaluations == base["evaluations"] + 2
    assert applied.budget.llm_calls == base["llm_calls"] + 1
    assert applied.prior_runtime_seconds == pytest.approx(base["runtime_seconds"] + 5.0)
    assert applied.post_checkpoint_consumption["evaluations"] == 2
    assert applied.post_checkpoint_consumption["llm_calls"] == 1
    assert applied.sources == (rr.BUDGET_SOURCE_CHECKPOINT, rr.BUDGET_SOURCE_MANIFEST)


def test_later_record_with_lower_counters_is_tampering(crashed):
    checkpoint = _checkpoint(crashed)
    later = json.loads(json.dumps(checkpoint.budget_snapshot))
    later["consumed"]["llm_calls"] -= 1
    later["wall_clock"]["updated_at"] = "9999-12-31T00:00:00Z"
    with pytest.raises(RuntimeRestoreTamperError) as info:
        rr.pre_apply_budget(crashed["config"], manifest_snapshot=later, checkpoint=checkpoint)
    assert info.value.code == "budget_counter_regression"
    assert "llm_calls" in info.value.actual


def test_checkpoint_counters_must_match_its_snapshot(crashed):
    checkpoint = _checkpoint(crashed)
    from dataclasses import replace

    counters = dict(checkpoint.budget_counters)
    counters["llm_calls"] += 1
    forged = replace(checkpoint, budget_counters=counters)
    with pytest.raises(RuntimeRestoreTamperError) as info:
        rr.pre_apply_budget(crashed["config"], manifest_snapshot=None, checkpoint=forged)
    assert info.value.code == "checkpoint_budget_inconsistent"


def test_no_budget_record_fails_closed(crashed):
    with pytest.raises(RuntimeRestoreTamperError) as info:
        rr.pre_apply_budget(crashed["config"], manifest_snapshot=None, checkpoint=None)
    assert info.value.code == "budget_unrecorded"


def test_exhausted_budget_is_reported(crashed):
    checkpoint = _checkpoint(crashed)
    config = _config(crashed["tmp_path"], "crashed")
    applied = rr.pre_apply_budget(config, manifest_snapshot=None, checkpoint=checkpoint)
    assert applied.exhausted_limits == ()

    snapshot = json.loads(json.dumps(checkpoint.budget_snapshot))
    snapshot["consumed"]["llm_calls"] = 100
    applied = rr.pre_apply_budget(config, manifest_snapshot=snapshot, checkpoint=None)
    assert "max_llm_calls" in applied.exhausted_limits
    assert applied.budget.check_before_llm_call() == "max_llm_calls"


def test_outstanding_work_reduces_evaluation_headroom(crashed):
    checkpoint = _checkpoint(crashed)
    applied = rr.pre_apply_budget(crashed["config"], manifest_snapshot=None, checkpoint=checkpoint)
    outstanding = rr.outstanding_work(checkpoint)
    reruns = outstanding.uncertain_evaluations + outstanding.pending_resubmissions
    assert applied.uncertain_evaluations == outstanding.uncertain_evaluations
    assert applied.pending_resubmissions == outstanding.pending_resubmissions
    assert applied.headroom["max_evaluations"] == 100 - applied.budget.evaluations - reruns


class _JournalOnly:
    def __init__(self, journal, pending=()):
        self.journal = tuple(journal)
        self.pending = tuple(pending)


class _Pending:
    def __init__(self, candidate_id, result=None):
        self.candidate_id = candidate_id
        self.result = result


def test_outstanding_work_charges_open_dispatches_and_reports_intents():
    journal = [
        {"kind": "dispatch", "candidate_id": "s0"},
        {"kind": "seed", "candidate_id": "s0"},
        {"kind": "proposal_intent", "step": 0},
        {"kind": "proposal", "step": 0, "candidate_id": "c0"},
        {"kind": "proposal_intent", "step": 1},
        {"kind": "proposal", "step": 1, "candidate_id": "c1"},
        {"kind": "proposal_intent", "step": 2},
        {"kind": "proposal", "step": 2, "candidate_id": "c2"},
        {"kind": "proposal_intent", "step": 3},
        {"kind": "dispatch", "candidate_id": "c0"},
        {"kind": "dispatch", "candidate_id": "c1"},
        {"kind": "dispatch_resolved", "candidate_id": "c1", "outcome": "not_started"},
        {"kind": "dispatch", "candidate_id": "c2"},
    ]
    pending = [_Pending("c0"), _Pending("c1"), _Pending("c2", result=object())]
    outstanding = rr.outstanding_work(_JournalOnly(journal, pending))
    # c0: dispatched, no result -> lost; c1: resolved not_started -> resubmit;
    # c2: dispatched with a persisted result -> reused, not charged.
    assert outstanding == rr.OutstandingWork(
        uncertain_evaluations=1, pending_resubmissions=1, open_proposal_intents=1
    )


def test_outstanding_work_without_checkpoint_is_empty():
    assert rr.outstanding_work(None) == rr.OutstandingWork()


# --------------------------------------------------------------- manifest rng


def test_manifest_rng_snapshot_restores_without_checkpoint(crashed):
    from libreevolve.core.loop import _runtime_rng_state

    rng = random.Random(SEED)
    rng.random()
    _edit_manifest(
        crashed,
        lambda manifest: manifest["runtime"].__setitem__("rng", _runtime_rng_state(rng, SEED)),
    )
    controller_checkpoint_path(crashed["run_dir"]).unlink()

    plan = _plan(crashed)
    assert plan.checkpoint is None
    assert plan.rng_source == rr.RNG_SOURCE_MANIFEST
    assert plan.restore_rng(crashed["config"]).getstate() == rng.getstate()
    assert plan.budget.sources == (rr.BUDGET_SOURCE_MANIFEST,)
    assert plan.restore_scheduler(FakeScheduler()) is False


def test_tampered_manifest_rng_snapshot_is_rejected(crashed):
    from libreevolve.core.loop import _runtime_rng_state

    record = _runtime_rng_state(random.Random(SEED), SEED)
    record["state"]["internal_state"][0] ^= 1
    _edit_manifest(crashed, lambda manifest: manifest["runtime"].__setitem__("rng", record))
    controller_checkpoint_path(crashed["run_dir"]).unlink()

    with pytest.raises(RuntimeRestoreTamperError) as info:
        _plan(crashed)
    assert info.value.code == "rng_state_digest_mismatch"
    assert info.value.kind == KIND_TAMPERED
