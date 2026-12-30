"""Offline tests for evolve() controller checkpoints and resume (#252).

A fictional problem, a scripted fake LLM and the real local validator
subprocess. Runs are interrupted by an exception raised from the fake LLM at a
chosen call, never by timing. No model requests are made.
"""

from __future__ import annotations

import json
import dataclasses
import hashlib
from pathlib import Path
from unittest.mock import patch

import pytest

import libreevolve.core.loop as loop_module
from libreevolve.core.archive_event_replay import ArchiveEventReplayEngine
from libreevolve.core.controller_checkpoint import (
    CONTROLLER_CHECKPOINT_SCHEMA,
    ControllerCheckpointCorruptError,
    ControllerCheckpointMismatchError,
    ControllerCheckpointMissingError,
    controller_checkpoint_path,
    load_controller_checkpoint,
)
from libreevolve.core.evaluation_window import ASYNC_EVALUATION_WINDOW_SCHEMA
from libreevolve.core.evolve_resume import (
    EVOLVE_CONTROLLER_CHECKPOINT_RUNTIME_SCHEMA,
    EVOLVE_RESUME_RUNTIME_SCHEMA,
    EvolveResumeError,
    load_evolve_resume_bundle,
)
from libreevolve.core.loop import evolve
from tests.core.test_loop import (
    MISS,
    TO_2,
    TO_3,
    TO_4,
    TO_INVALID,
    _async,
    _config as _base_config,
    _FakeLLM,
    _problem,
    _rows,
    _runtime,
)

def _config(tmp_path, name, **overrides):
    overrides.setdefault("max_evaluations", 100)
    overrides.setdefault("max_llm_calls", 100)
    overrides.setdefault("max_llm_provider_attempts", 100)
    return _base_config(tmp_path, name, **overrides)


RESPONSES = [TO_3, TO_INVALID, TO_4, TO_2, MISS, TO_3, TO_2, TO_4]


class _Interrupt(BaseException):
    """Stands in for a cancellation that reaches evolve() mid-generation."""


class _ScriptedLLM(_FakeLLM):
    """Answers call ``n`` with ``responses[n]``; raises at ``interrupt_at``."""

    def __init__(self, responses, *, offset=0, interrupt_at=None):
        super().__init__(responses)
        self.offset = offset
        self.interrupt_at = interrupt_at

    def generate(self, prompt, role="mutation"):
        index = self.offset + len(self.prompts)
        if self.interrupt_at is not None and index == self.interrupt_at:
            raise _Interrupt(f"interrupted at call {index}")
        self.responses = [RESPONSES[index % len(RESPONSES)]]
        return super().generate(prompt, role)


def _run(tmp_path, config, *, offset=0, interrupt_at=None, **kwargs):
    llm = _ScriptedLLM(RESPONSES, offset=offset, interrupt_at=interrupt_at)
    with patch.object(loop_module, "build_llm", return_value=llm):
        best = evolve(_problem(tmp_path), config, **kwargs)
    return best, Path(config.log_dir) / config.problem_name


def _interrupted(tmp_path, name, *, interrupt_at=4, **overrides):
    config = _config(tmp_path, name, max_generations=4, **overrides)
    with pytest.raises(_Interrupt):
        _run(tmp_path, config, interrupt_at=interrupt_at, controller_checkpoint=True)
    return config, Path(config.log_dir) / name


def _replay_verified(config, run_dir) -> dict:
    replay = ArchiveEventReplayEngine(config, metric_order=["score"]).replay_run_dir(run_dir)
    assert replay["status"] == "verified"
    assert replay["archive_state_match"] is True
    assert replay["admission_stream_committed"] is True
    return replay


def _generated_trace(run_dir: Path) -> list[tuple]:
    return [
        (row["id"], row["parent_id"], row["generation"], row["fitness"])
        for row in _rows(run_dir, "history.jsonl")
        if row["generation"] > 0
    ]


# ---------------------------------------------------------------- recording


def test_default_run_writes_no_checkpoint_and_no_resume_blocks(tmp_path):
    _best, run_dir = _run(tmp_path, _config(tmp_path, "plain", max_generations=2))

    assert not (run_dir / "checkpoints").exists()
    runtime = _runtime(run_dir)
    assert "evolve_controller_checkpoint" not in runtime
    assert "evolve_resume" not in runtime
    assert runtime["rng"]["resume_status"] == loop_module._RNG_RESUME_STATUS_LEGACY_NOT_WIRED


def test_checkpoint_is_written_at_each_generation_boundary(tmp_path):
    config = _config(tmp_path, "recorded", max_generations=3)
    _best, run_dir = _run(tmp_path, config, controller_checkpoint=True)

    checkpoint = load_controller_checkpoint(controller_checkpoint_path(run_dir))
    cursor = checkpoint.cursor
    # Written at the start of generations 0, 1 and 2; the last one covers
    # the seed and the first two generations' four steps.
    assert (cursor.seeds_completed, cursor.next_step, cursor.generations_completed) == (1, 4, 2)
    assert cursor.total_steps == 6
    assert checkpoint.pending == ()
    assert CONTROLLER_CHECKPOINT_SCHEMA == "libreevolve.controller_checkpoint.v2"
    kinds = [event["kind"] for event in checkpoint.journal]
    step = ["proposal_intent", "proposal", "dispatch", "admission"]
    assert kinds == [
        "dispatch", "seed",
        *step, *step, "generation_complete",
        *step, *step, "generation_complete",
    ]
    history_ids = [row["id"] for row in _rows(run_dir, "history.jsonl")]
    proposal_ids = [e["candidate_id"] for e in checkpoint.journal if e["kind"] == "proposal"]
    seed_ids = [e["candidate_id"] for e in checkpoint.journal if e["kind"] == "seed"]
    assert history_ids[:5] == seed_ids + proposal_ids

    runtime = _runtime(run_dir)
    record = runtime["evolve_controller_checkpoint"]
    assert record["schema"] == EVOLVE_CONTROLLER_CHECKPOINT_RUNTIME_SCHEMA
    assert record["checkpoint_schema"] == CONTROLLER_CHECKPOINT_SCHEMA
    assert record["checkpoints_written"] == 3
    assert record["path"] == "checkpoints/controller_checkpoint.json"
    assert record["run_fingerprint"] == checkpoint.run_fingerprint
    assert runtime["run_artifact_bundle_report"]["validation"]["ok"] is True
    _replay_verified(config, run_dir)


def test_checkpoint_records_skipped_llm_failure_steps(tmp_path):
    class _Failing(_ScriptedLLM):
        def generate(self, prompt, role="mutation"):
            if self.offset + len(self.prompts) == 1:
                self.prompts.append(prompt)
                raise RuntimeError("provider unavailable")
            return super().generate(prompt, role)

    config = _config(tmp_path, "skipped", max_generations=4)
    llm = _Failing(RESPONSES, interrupt_at=4)
    with patch.object(loop_module, "build_llm", return_value=llm), pytest.raises(_Interrupt):
        evolve(_problem(tmp_path), config, controller_checkpoint=True)
    run_dir = Path(config.log_dir) / "skipped"

    checkpoint = load_controller_checkpoint(controller_checkpoint_path(run_dir))
    admissions = [event for event in checkpoint.journal if event["kind"] == "admission"]
    assert admissions[1]["status"] == "llm_mutation_failed"
    assert admissions[1]["result"] is None
    failures = _rows(run_dir, "failure_history.jsonl")
    assert admissions[1]["candidate_id"] in {row["program_id"] for row in failures}
    bundle = load_evolve_resume_bundle(run_dir)
    assert bundle.validation["skipped_steps_restored"] == 1


# ------------------------------------------------------------------- resume


def test_resumed_run_continues_the_interrupted_trace(tmp_path):
    reference_config = _config(tmp_path, "reference", max_generations=4)
    reference_best, reference_dir = _run(tmp_path, reference_config)
    source_config, source_dir = _interrupted(tmp_path, "interrupted")
    assert _runtime(source_dir)["status"] == "aborted"

    bundle = load_evolve_resume_bundle(source_dir)
    assert bundle.validation["ok"] is True
    assert bundle.generations_completed == 2
    assert bundle.start_step == 4
    assert (bundle.validation["seeds_restored"], bundle.validation["candidates_restored"]) == (1, 4)

    resumed_config = _config(tmp_path, "resumed", max_generations=4)
    best, resumed_dir = _run(
        tmp_path,
        resumed_config,
        offset=bundle.start_step,
        resume_from=bundle,
        controller_checkpoint=True,
    )

    # Same programs, parents, generations and scores as the run that was
    # never interrupted: restored rows first, then the continued generations.
    reference_trace = _generated_trace(reference_dir)
    assert len(reference_trace) == 8
    assert _generated_trace(resumed_dir) == reference_trace
    assert (best.id, best.fitness) == (reference_best.id, reference_best.fitness)

    runtime = _runtime(resumed_dir)
    assert runtime["status"] == "completed"
    assert runtime["run_artifact_bundle_report"]["validation"]["ok"] is True
    assert runtime["rng"]["resume_status"] == loop_module._RNG_RESUME_STATUS_RESTORED
    resume = runtime["evolve_resume"]
    assert resume["schema"] == EVOLVE_RESUME_RUNTIME_SCHEMA
    assert resume["trace_replay"] is False
    assert resume["generations_completed"] == 2
    assert "prompt_database_bandit_statistics" in resume["unsupported_surfaces"]
    # Restored budget counters plus the continued work equal the reference.
    reference_consumed = _runtime(reference_dir)["consumed"]
    for field in ("generations_completed", "evaluations"):
        assert runtime["consumed"][field] == reference_consumed[field], field
    # The request the interrupt cut off is charged once as uncertain work.
    assert resume["uncertain_charges"] == {
        "evaluations": 0, "llm_calls": 1, "llm_provider_attempts": 1,
    }
    assert runtime["consumed"]["llm_calls"] == reference_consumed["llm_calls"] + 1
    _replay_verified(resumed_config, resumed_dir)
    # The resumed run keeps checkpointing: its journal covers the whole run.
    chained = load_controller_checkpoint(controller_checkpoint_path(resumed_dir))
    assert chained.run_fingerprint == bundle.run_fingerprint
    assert chained.cursor.generations_completed == 3


def test_resumed_async_run_is_replay_verified(tmp_path):
    source_config, source_dir = _interrupted(tmp_path, "async-source", **_async())
    bundle = load_evolve_resume_bundle(source_dir)
    resumed_config = _config(tmp_path, "async-resumed", max_generations=4, **_async())

    _best, resumed_dir = _run(
        tmp_path, resumed_config, offset=bundle.start_step, resume_from=bundle
    )

    runtime = _runtime(resumed_dir)
    assert runtime["status"] == "completed"
    window = runtime["async_evaluation_window"]
    assert window["schema"] == ASYNC_EVALUATION_WINDOW_SCHEMA
    assert "fallback_reason" not in window
    assert runtime["evolve_resume"]["start_step"] == 4
    assert runtime["run_artifact_bundle_report"]["validation"]["ok"] is True
    generations = sorted({row["generation"] for row in _rows(resumed_dir, "history.jsonl")})
    assert generations == [0, 1, 2, 3, 4]
    _replay_verified(resumed_config, resumed_dir)


def test_resume_serves_restored_evaluations_from_the_cache(tmp_path):
    _config_, source_dir = _interrupted(tmp_path, "cache-source")
    bundle = load_evolve_resume_bundle(source_dir)
    evaluated: list[str] = []
    original = loop_module.CascadeEvaluator.evaluate

    def evaluate(evaluator, workspace, diff_error=None, **kwargs):
        evaluated.append(workspace.code)
        return original(evaluator, workspace, diff_error, **kwargs)

    with patch.object(loop_module.CascadeEvaluator, "evaluate", evaluate):
        _run(
            tmp_path,
            _config(tmp_path, "cache-resumed", max_generations=4),
            offset=bundle.start_step,
            resume_from=bundle,
        )

    # The seed is never re-evaluated, and a later child equal to a restored
    # program is a cache hit, not a fresh evaluation.
    assert "x=1\n" not in evaluated
    cache_statuses = [
        row["evaluation"]["metadata"]["evaluation_cache"]["status"]
        for row in _rows(Path(tmp_path / "runs" / "cache-resumed"), "history.jsonl")
        if row["generation"] > 2
    ]
    assert "hit" in cache_statuses
    assert len(evaluated) == sum(1 for status in cache_statuses if status != "hit")


# ------------------------------------------------------------ validation


def test_bundle_requires_a_checkpoint(tmp_path):
    _best, run_dir = _run(tmp_path, _config(tmp_path, "nocheckpoint"))
    with pytest.raises(ControllerCheckpointMissingError):
        load_evolve_resume_bundle(run_dir)


def test_bundle_rejects_a_tampered_checkpoint(tmp_path):
    _config_, run_dir = _interrupted(tmp_path, "tampered")
    path = controller_checkpoint_path(run_dir)
    record = json.loads(path.read_text(encoding="utf-8"))
    record["payload"]["cursor"]["generations_completed"] = 1
    path.write_text(json.dumps(record), encoding="utf-8")
    with pytest.raises(ControllerCheckpointCorruptError):
        load_evolve_resume_bundle(run_dir)


def test_bundle_rejects_history_that_disagrees_with_the_journal(tmp_path):
    _config_, run_dir = _interrupted(tmp_path, "history-edit")
    history = run_dir / "history.jsonl"
    rows = _rows(run_dir, "history.jsonl")
    target = next(row for row in rows if row["generation"] == 1)
    target["fitness"] = 0.123
    history.write_text(
        "".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8"
    )
    with pytest.raises(EvolveResumeError) as caught:
        load_evolve_resume_bundle(run_dir)
    assert caught.value.code == "history_mismatch"


def test_bundle_rejects_history_missing_a_journal_program(tmp_path):
    _config_, run_dir = _interrupted(tmp_path, "history-drop")
    rows = _rows(run_dir, "history.jsonl")
    (run_dir / "history.jsonl").write_text(
        "".join(json.dumps(row) + "\n" for row in rows[:-1]), encoding="utf-8"
    )
    with pytest.raises(EvolveResumeError) as caught:
        load_evolve_resume_bundle(run_dir)
    assert caught.value.code == "history_mismatch"


def test_bundle_checks_an_expected_fingerprint(tmp_path):
    _config_, run_dir = _interrupted(tmp_path, "fingerprint")
    with pytest.raises(ControllerCheckpointMismatchError):
        load_evolve_resume_bundle(run_dir, run_fingerprint="0" * 64)


def test_resume_refuses_a_changed_config_before_writing(tmp_path):
    _config_, run_dir = _interrupted(tmp_path, "changed-source")
    bundle = load_evolve_resume_bundle(run_dir)
    changed = _config(tmp_path, "changed", max_generations=4, seed=12)
    with pytest.raises(EvolveResumeError) as caught:
        _run(tmp_path, changed, resume_from=bundle)
    assert caught.value.code == "fingerprint_mismatch"
    assert not (Path(changed.log_dir) / "changed").exists()


def test_resume_checkpoint_with_pre_resurfacing_fingerprint(tmp_path):
    # Reproduce the v1 fingerprint algorithm against the old config fields.
    def old_fingerprint(config, *, seed_workspace_sha256, evaluation_cache_contract_sha256):
        excluded = {"log_dir", "problem_name", "run_id", "run_collision_policy",
                    "resurface_feedback_name", "resurface_descriptor_name",
                    "map_elites_descriptor_mode"}
        value = {
            "schema": "libreevolve.evolve_resume_fingerprint.v1",
            "config": {f.name: getattr(config, f.name) for f in dataclasses.fields(config)
                       if f.name not in excluded},
            "seed_workspace_sha256": list(seed_workspace_sha256),
            "evaluation_cache_contract_sha256": evaluation_cache_contract_sha256,
        }
        return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":"),
                                         default=str).encode()).hexdigest()

    with patch.object(loop_module, "evolve_run_fingerprint", old_fingerprint):
        _, source = _interrupted(tmp_path, "old-source")
    bundle = load_evolve_resume_bundle(source)
    for option in ({"resurface_feedback_name": "clarity"},
                   {"resurface_descriptor_name": "diversity"}):
        with pytest.raises(EvolveResumeError, match="different config"):
            _run(tmp_path, _config(tmp_path, "changed-name", max_generations=4, **option),
                 resume_from=bundle)
    _run(tmp_path, _config(tmp_path, "old-resumed", max_generations=4),
         offset=bundle.start_step, resume_from=bundle)


def test_failed_valid_seed_stays_excluded_across_resumes(tmp_path):
    databases = []
    original = loop_module.ProgramDatabase

    class CapturingDatabase(original):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            databases.append(self)

    def run(config, **kwargs):
        problem = _problem(tmp_path)
        problem.initial_programs = ["x=2\n", "x=1\ny=0\n"]
        llm = _ScriptedLLM(RESPONSES, offset=kwargs.pop("offset", 0),
                           interrupt_at=kwargs.pop("interrupt_at", None))
        with patch.object(loop_module, "build_llm", return_value=llm):
            evolve(problem, config, **kwargs)

    options = dict(max_generations=4, n_islands=1, map_elites_bins=1,
                   elite_archive_size=1, inspiration_strategy="resurface_metric")
    with patch.object(loop_module, "ProgramDatabase", CapturingDatabase):
        with pytest.raises(_Interrupt):
            run(_config(tmp_path, "failed-source", **options), interrupt_at=2,
                controller_checkpoint=True)
        bundle = load_evolve_resume_bundle(tmp_path / "runs" / "failed-source")
        seed_failure = next(r for r in bundle.failure_records if r["record_type"] == "seed")
        failed_id = seed_failure["program_id"]
        assert seed_failure["is_valid"] and seed_failure["admission_reason"] == "not_improving_cell"
        for name, stop in (("failed-resumed", 4), ("failed-resumed-again", 6)):
            with pytest.raises(_Interrupt):
                run(_config(tmp_path, name, **options), offset=bundle.start_step,
                    interrupt_at=stop, resume_from=bundle, controller_checkpoint=True)
            db = databases[-1]
            assert failed_id not in [p.id for p in db.resurface_by_metric("score", 100)]
            db._failed_program_ids.remove(failed_id)
            assert failed_id in [p.id for p in db.resurface_by_metric("score", 100)]
            bundle = load_evolve_resume_bundle(tmp_path / "runs" / name)
            assert failed_id in {r["program_id"] for r in bundle.failure_records}


def test_resume_refuses_its_own_run_directory(tmp_path):
    config, run_dir = _interrupted(tmp_path, "same-dir")
    bundle = load_evolve_resume_bundle(run_dir)
    with pytest.raises(EvolveResumeError) as caught:
        _run(tmp_path, config, resume_from=bundle)
    assert caught.value.code == "resume_same_run_dir"


@pytest.mark.parametrize(
    ("overrides", "code"),
    [
        ({"meta_prompt_interval": 1}, "meta_prompt_unsupported"),
        ({"parent_selection_strategy": "visit_balanced"}, "parent_strategy_unsupported"),
    ],
)
def test_checkpointing_refuses_state_it_cannot_restore(tmp_path, overrides, code):
    config = _config(tmp_path, "refused", **overrides)
    with pytest.raises(EvolveResumeError) as caught:
        _run(tmp_path, config, controller_checkpoint=True)
    assert caught.value.code == code
    assert not (Path(config.log_dir) / "refused").exists()


def test_checkpointing_refuses_cross_generation_lookahead(tmp_path):
    config = _config(
        tmp_path,
        "lookahead",
        async_generation_window=2,
        **_async(),
    )
    if loop_module.effective_generation_window(config) <= 1:
        pytest.skip("this config keeps the generation barrier")
    with pytest.raises(EvolveResumeError) as caught:
        _run(tmp_path, config, controller_checkpoint=True)
    assert caught.value.code == "lookahead_unsupported"


def test_resume_argument_types_are_checked(tmp_path):
    config = _config(tmp_path, "types")
    with pytest.raises(TypeError, match="resume_from"):
        _run(tmp_path, config, resume_from=str(tmp_path))
    with pytest.raises(TypeError, match="controller_checkpoint"):
        _run(tmp_path, config, controller_checkpoint="yes")


def test_resume_never_evaluates_past_max_evaluations(tmp_path):
    # Seed + 4 children are restored; the cap leaves room for 2 more.
    cap = 7
    _config_, source_dir = _interrupted(tmp_path, "cap-source", max_evaluations=cap)
    bundle = load_evolve_resume_bundle(source_dir)
    restored = bundle.checkpoint.budget_snapshot["consumed"]["evaluations"]
    assert restored == 5
    physical: list[str] = []
    original = loop_module.CascadeEvaluator.evaluate

    def evaluate(evaluator, workspace, diff_error=None, **kwargs):
        physical.append(workspace.code)
        return original(evaluator, workspace, diff_error, **kwargs)

    resumed_config = _config(tmp_path, "cap-resumed", max_generations=4, max_evaluations=cap)
    with patch.object(loop_module.CascadeEvaluator, "evaluate", evaluate):
        _run(tmp_path, resumed_config, offset=bundle.start_step, resume_from=bundle)

    runtime = _runtime(resumed_dir := Path(resumed_config.log_dir) / "cap-resumed")
    assert runtime["stop_reason"] == "max_evaluations"
    assert runtime["consumed"]["evaluations"] <= cap
    assert restored + len(physical) <= cap
    _replay_verified(resumed_config, resumed_dir)


def test_resume_keeps_pinned_seed_islands(tmp_path):
    def two_seed_problem(tmp_path):
        problem = _problem(tmp_path)
        problem.initial_programs = ["x=1\n", "x=1\ny=0\n"]
        return problem

    overrides = {"n_islands": 2, "seed_island_assignment": "seed_index_modulo"}

    def run(config, **kwargs):
        llm = _ScriptedLLM(RESPONSES, offset=kwargs.pop("offset", 0),
                           interrupt_at=kwargs.pop("interrupt_at", None))
        with patch.object(loop_module, "build_llm", return_value=llm):
            evolve(two_seed_problem(tmp_path), config, **kwargs)
        return Path(config.log_dir) / config.problem_name

    source_config = _config(tmp_path, "pins-source", max_generations=4, **overrides)
    with pytest.raises(_Interrupt):
        run(source_config, interrupt_at=4, controller_checkpoint=True)
    bundle = load_evolve_resume_bundle(Path(source_config.log_dir) / "pins-source")
    assert bundle.validation["seeds_restored"] == 2
    resumed_config = _config(tmp_path, "pins-resumed", max_generations=4, **overrides)
    resumed_dir = run(resumed_config, offset=bundle.start_step, resume_from=bundle)

    def seed_islands(run_dir):
        return {
            row["program_id"]: row["island_id"]
            for row in _rows(run_dir, "archive_events.jsonl")
            if row["program_id"].startswith("candidate-seed-")
        }

    islands = seed_islands(resumed_dir)
    assert islands == seed_islands(Path(source_config.log_dir) / "pins-source")
    assert sorted(islands.values()) == [0, 1]
    _replay_verified(resumed_config, resumed_dir)


# ------------------------------------------- review reproductions (#626)


class _Counter:
    def __init__(self, interrupt_at=None):
        self.value = 0
        self.interrupt_at = interrupt_at

    def take(self) -> int:
        index = self.value
        self.value += 1
        if self.interrupt_at is not None and index == self.interrupt_at:
            raise _Interrupt(f"interrupted at request {index}")
        return index


class _ScriptedBackend:
    """An offline LLMBackend for a real LLMEnsemble; responses follow one shared counter."""

    def __init__(self, name, counter, offset=0):
        self.name = name
        self.counter = counter
        self.offset = offset
        self.provider_response_metadata: dict = {}

    def generate(self, prompt: str, **_kwargs: object) -> str:
        return RESPONSES[(self.offset + self.counter.take()) % len(RESPONSES)]


def _ensemble_run(tmp_path, config, *, offset=0, interrupt_after_requests=None, **kwargs):
    """Run with a real LLMEnsemble. The ensemble runs backends on a worker
    thread, so an interrupt is raised from the next evaluator call instead."""
    from libreevolve.llm.ensemble import LLMEnsemble

    counter = _Counter()
    ensemble = LLMEnsemble(
        [_ScriptedBackend("a", counter, offset), _ScriptedBackend("b", counter, offset)],
        max_call_attempts=1,
    )
    original = loop_module.CascadeEvaluator.evaluate

    def evaluate(evaluator, workspace, diff_error=None, **kw):
        if interrupt_after_requests is not None and counter.value >= interrupt_after_requests:
            raise _Interrupt(f"interrupted after request {counter.value}")
        return original(evaluator, workspace, diff_error, **kw)

    with (
        patch.object(loop_module, "build_llm", return_value=ensemble),
        patch.object(loop_module.CascadeEvaluator, "evaluate", evaluate),
    ):
        evolve(_problem(tmp_path), config, **kwargs)
    return Path(config.log_dir) / config.problem_name, ensemble, counter


def test_real_ensemble_scheduler_state_is_checkpointed_and_restored(tmp_path):
    reference_dir, reference, _ = _ensemble_run(
        tmp_path, _config(tmp_path, "sched-ref", max_generations=4)
    )
    source_config = _config(tmp_path, "sched-src", max_generations=4)
    with pytest.raises(_Interrupt):
        _ensemble_run(
            tmp_path, source_config, interrupt_after_requests=5, controller_checkpoint=True
        )
    bundle = load_evolve_resume_bundle(Path(source_config.log_dir) / "sched-src")
    assert bundle.checkpoint.scheduler_state is not None
    assert bundle.checkpoint.scheduler_state["total"] == 4

    resumed_dir, resumed, _ = _ensemble_run(
        tmp_path,
        _config(tmp_path, "sched-res", max_generations=4),
        offset=bundle.start_step,
        resume_from=bundle,
    )

    # Request 4 ran before the crash and is charged as uncertain work.
    assert bundle.uncertain_charges == {
        "evaluations": 1, "llm_calls": 1, "llm_provider_attempts": 1,
    }
    assert resumed.total == reference.total == 8
    assert resumed.counts == reference.counts
    record = _runtime(resumed_dir)["evolve_resume"]
    assert record["llm_scheduler_restored"] is True
    assert "llm_scheduler" in record["restored_surfaces"]
    assert _generated_trace(resumed_dir) == _generated_trace(reference_dir)


def test_resume_does_not_claim_a_scheduler_it_did_not_restore(tmp_path):
    _config_, source_dir = _interrupted(tmp_path, "nosched-src")
    bundle = load_evolve_resume_bundle(source_dir)
    assert bundle.checkpoint.scheduler_state is None  # the scripted fake has none
    _best, resumed_dir = _run(
        tmp_path,
        _config(tmp_path, "nosched-res", max_generations=4),
        offset=bundle.start_step,
        resume_from=bundle,
    )
    record = _runtime(resumed_dir)["evolve_resume"]
    assert record["llm_scheduler_restored"] is False
    assert "llm_scheduler" not in record["restored_surfaces"]


def test_a_completed_run_cannot_be_resumed(tmp_path):
    config = _config(
        tmp_path, "complete", max_generations=2, max_llm_calls=4, max_evaluations=5
    )
    _run(tmp_path, config, controller_checkpoint=True)
    run_dir = Path(config.log_dir) / "complete"
    assert _runtime(run_dir)["status"] == "completed"
    with pytest.raises(EvolveResumeError) as caught:
        load_evolve_resume_bundle(run_dir)
    assert caught.value.code == "source_run_completed"


def test_mid_generation_crash_resume_stays_within_hard_caps(tmp_path):
    # One seed, 2 generations of 3, caps of 6 LLM calls and 7 evaluations.
    # The crash comes at request 4, after request 3 was answered and evaluated
    # in generation 1, so that work is past the generation-1 checkpoint.
    caps = {"max_llm_calls": 6, "max_llm_provider_attempts": 6, "max_evaluations": 7}
    physical = {"llm": 0, "evaluations": 0}
    original = loop_module.CascadeEvaluator.evaluate

    def evaluate(evaluator, workspace, diff_error=None, **kwargs):
        physical["evaluations"] += 1
        return original(evaluator, workspace, diff_error, **kwargs)

    class _Counting(_ScriptedLLM):
        def generate(self, prompt, role="mutation"):
            physical["llm"] += 1  # a request that raises still counts as sent
            return super().generate(prompt, role)

    def run(config, **kwargs):
        llm = _Counting(RESPONSES, offset=kwargs.pop("offset", 0),
                        interrupt_at=kwargs.pop("interrupt_at", None))
        with (
            patch.object(loop_module, "build_llm", return_value=llm),
            patch.object(loop_module.CascadeEvaluator, "evaluate", evaluate),
        ):
            evolve(_problem(tmp_path), config, **kwargs)

    source_config = _config(
        tmp_path, "crash-src", max_generations=2, proposals_per_generation=3, **caps
    )
    with pytest.raises(_Interrupt):
        run(source_config, interrupt_at=4, controller_checkpoint=True)
    assert physical == {"llm": 5, "evaluations": 5}
    bundle = load_evolve_resume_bundle(Path(source_config.log_dir) / "crash-src")
    assert bundle.start_step == 3
    assert bundle.validation["uncertain_charges"] == {
        "evaluations": 1,
        "llm_calls": 2,
        "llm_provider_attempts": 2,
    }

    resumed_config = _config(
        tmp_path, "crash-res", max_generations=2, proposals_per_generation=3, **caps
    )
    run(resumed_config, offset=bundle.start_step, resume_from=bundle)

    assert physical["llm"] <= caps["max_llm_calls"]
    assert physical["evaluations"] <= caps["max_evaluations"]
    runtime = _runtime(Path(resumed_config.log_dir) / "crash-res")
    assert runtime["consumed"]["llm_calls"] <= caps["max_llm_calls"]
    assert runtime["consumed"]["evaluations"] <= caps["max_evaluations"]
    assert runtime["evolve_resume"]["uncertain_charges"]["llm_calls"] == 2
    _replay_verified(resumed_config, Path(resumed_config.log_dir) / "crash-res")


def _migration_rows(run_dir: Path) -> list[dict]:
    return [
        {key: value for key, value in row.items() if "time" not in key and not key.endswith("_at")}
        for row in _rows(run_dir, "archive_events.jsonl")
        if row["event_type"] == "migration"
    ]


def test_migration_resume_matches_the_uninterrupted_run(tmp_path):
    overrides = {
        "max_generations": 4,
        "n_islands": 2,
        "seed": 73,
        "migration_interval": 1,
        "migration_ratio": 1.0,
    }
    _best, reference_dir = _run(tmp_path, _config(tmp_path, "mig-ref", **overrides))
    source_config = _config(tmp_path, "mig-src", **overrides)
    with pytest.raises(_Interrupt):
        _run(tmp_path, source_config, interrupt_at=4, controller_checkpoint=True)
    bundle = load_evolve_resume_bundle(Path(source_config.log_dir) / "mig-src")
    resumed_config = _config(tmp_path, "mig-res", **overrides)
    _best, resumed_dir = _run(
        tmp_path, resumed_config, offset=bundle.start_step, resume_from=bundle
    )

    assert _generated_trace(resumed_dir) == _generated_trace(reference_dir)
    assert _migration_rows(resumed_dir) == _migration_rows(reference_dir)
    cache = [
        row["evaluation"]["metadata"].get("evaluation_cache", {}).get("status")
        for row in _rows(resumed_dir, "history.jsonl")
    ]
    reference_cache = [
        row["evaluation"]["metadata"].get("evaluation_cache", {}).get("status")
        for row in _rows(reference_dir, "history.jsonl")
    ]
    assert cache == reference_cache
    reference_consumed = _runtime(reference_dir)["consumed"]
    resumed_consumed = _runtime(resumed_dir)["consumed"]
    assert resumed_consumed["evaluations"] == reference_consumed["evaluations"]
    # The interrupted request is charged once as uncertain work.
    assert resumed_consumed["llm_calls"] == reference_consumed["llm_calls"] + 1
    assert _runtime(resumed_dir)["evolve_resume"]["migration_rounds_replayed"] >= 1
    _replay_verified(resumed_config, resumed_dir)
