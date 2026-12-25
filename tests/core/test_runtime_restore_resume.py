"""Offline tests for resuming evolve() with a runtime restore plan (#305).

A run is interrupted by an exception raised from a scripted fake LLM in the
middle of a generation, then resumed with and without a plan from
``plan_runtime_restore``. The real local validator subprocess evaluates
candidates; no model requests are made.
"""

from __future__ import annotations

import dataclasses
import json
from pathlib import Path

import pytest

from libreevolve.core.controller_checkpoint import (
    controller_checkpoint_path,
    load_controller_checkpoint,
)
from libreevolve.core.evolve_resume import EvolveResumeError, load_evolve_resume_bundle
from libreevolve.core.runtime_restore import (
    RUNTIME_RESTORE_APPLIED_SCHEMA,
    RuntimeRestoreIncompatibleError,
    RuntimeRestoreTamperError,
    plan_runtime_restore,
)
from tests.core.test_evolve_resume import (
    _config,
    _generated_trace,
    _interrupted,
    _replay_verified,
    _run,
)
from tests.core.test_loop import _problem, _runtime


def _plan(tmp_path, source_dir, config, **kwargs):
    problem = _problem(tmp_path)
    return plan_runtime_restore(
        source_dir,
        config,
        objective_schema=problem.objective_schema(),
        problem_dir=problem.problem_dir,
        **kwargs,
    )


def _edit_runtime(run_dir: Path, edit) -> None:
    path = run_dir / "manifest.json"
    manifest = json.loads(path.read_text(encoding="utf-8"))
    edit(manifest["runtime"])
    path.write_bytes(json.dumps(manifest).encode("utf-8"))


def _resume(tmp_path, name, bundle, **kwargs):
    config = _config(tmp_path, name, max_generations=4)
    best, run_dir = _run(
        tmp_path,
        config,
        offset=bundle.start_step,
        resume_from=bundle,
        controller_checkpoint=True,
        **kwargs,
    )
    return config, best, run_dir


# ---------------------------------------------------------------- round trip


def test_restore_plan_round_trip_matches_the_uninterrupted_run(tmp_path):
    reference_config = _config(tmp_path, "reference", max_generations=4)
    reference_best, reference_dir = _run(tmp_path, reference_config)
    source_config, source_dir = _interrupted(tmp_path, "interrupted")
    source_runtime = _runtime(source_dir)
    assert source_runtime["status"] == "aborted"

    resumed_config = _config(tmp_path, "resumed", max_generations=4)
    plan = _plan(tmp_path, source_dir, resumed_config)
    assert plan.archive_replay["status"] == "verified"
    assert plan.checkpoint.cursor.generations_completed == 2

    bundle = load_evolve_resume_bundle(source_dir)
    _config_, best, resumed_dir = _resume(tmp_path, "resumed", bundle, runtime_restore=plan)

    assert _generated_trace(resumed_dir) == _generated_trace(reference_dir)
    assert best.id == reference_best.id
    assert best.fitness == pytest.approx(reference_best.fitness)
    _replay_verified(resumed_config, resumed_dir)

    runtime = _runtime(resumed_dir)
    assert runtime["status"] == "completed"
    record = runtime["runtime_restore"]
    assert record["schema"] == RUNTIME_RESTORE_APPLIED_SCHEMA
    assert record["source_run_dir_name"] == "interrupted"
    assert record["archive_replay_status"] == "verified"
    assert record["identity"] == plan.identity.to_record()
    assert set(record["budget_sources"]) == {"controller_checkpoint", "manifest_runtime"}
    # The abort was recorded after the last checkpoint, so its runtime carries over.
    assert record["prior_runtime_seconds_carried"] is True
    segments = runtime["wall_clock"]["resume_segments"]
    assert [segment["kind"] for segment in segments][-1] == "resumed_process"
    assert len(segments) == len(plan.budget.prior_resume_segments) + 1
    assert runtime["consumed"]["runtime_seconds"] >= (
        source_runtime["consumed"]["runtime_seconds"] - 1e-6
    )
    # Hard counters reserved by dispatch intents are not charged twice.
    reference_consumed = _runtime(reference_dir)["consumed"]
    assert runtime["consumed"]["evaluations"] == reference_consumed["evaluations"]
    assert runtime["consumed"]["llm_calls"] == reference_consumed["llm_calls"] + 1
    # The resumed run keeps checkpointing from the same fingerprint.
    chained = load_controller_checkpoint(controller_checkpoint_path(resumed_dir))
    assert chained.run_fingerprint == bundle.run_fingerprint


def test_plan_and_plain_resume_produce_the_same_trace(tmp_path):
    _source_config, source_dir = _interrupted(tmp_path, "interrupted")
    plain_bundle = load_evolve_resume_bundle(source_dir)
    _c1, plain_best, plain_dir = _resume(tmp_path, "plain", plain_bundle)
    planned_config = _config(tmp_path, "planned", max_generations=4)
    plan = _plan(tmp_path, source_dir, planned_config)
    _c2, planned_best, planned_dir = _resume(
        tmp_path, "planned", load_evolve_resume_bundle(source_dir), runtime_restore=plan
    )

    assert _generated_trace(planned_dir) == _generated_trace(plain_dir)
    plain, planned = _runtime(plain_dir), _runtime(planned_dir)
    assert "runtime_restore" not in plain
    for counter in ("evaluations", "llm_calls", "llm_provider_attempts", "generations_completed"):
        assert planned["consumed"][counter] == plain["consumed"][counter], counter
    assert planned["evolve_resume"] == plain["evolve_resume"] | {
        "source_run_dir_name": planned["evolve_resume"]["source_run_dir_name"]
    }


def test_consumption_recorded_after_the_checkpoint_is_carried_into_the_resume(tmp_path):
    _source_config, source_dir = _interrupted(tmp_path, "interrupted")
    checkpoint = load_controller_checkpoint(controller_checkpoint_path(source_dir))
    base_seconds = checkpoint.budget_snapshot["consumed"]["evaluator_seconds"]

    def add_unreserved_work(runtime):
        runtime["consumed"]["evaluator_seconds"] = base_seconds + 5.0
        runtime["consumed"]["llm_seconds"] += 3.0

    _edit_runtime(source_dir, add_unreserved_work)
    config = _config(tmp_path, "resumed", max_generations=4)
    plan = _plan(tmp_path, source_dir, config)
    _c, _best, resumed_dir = _resume(
        tmp_path, "resumed", load_evolve_resume_bundle(source_dir), runtime_restore=plan
    )

    runtime = _runtime(resumed_dir)
    raised = runtime["runtime_restore"]["raised_counters"]
    assert raised["evaluator_seconds"]["to"] == pytest.approx(base_seconds + 5.0)
    assert "llm_seconds" in raised
    assert runtime["consumed"]["evaluator_seconds"] >= base_seconds + 5.0 - 1e-6
    # Progress counters are re-derived by running the interrupted generation again.
    assert not any(name.startswith("generations_") for name in raised)


# ------------------------------------------------------------- default path


def test_default_resume_and_run_record_no_runtime_restore(tmp_path):
    _best, plain_dir = _run(tmp_path, _config(tmp_path, "plain", max_generations=2))
    assert "runtime_restore" not in _runtime(plain_dir)
    _source_config, source_dir = _interrupted(tmp_path, "interrupted")
    _c, _best, resumed_dir = _resume(tmp_path, "resumed", load_evolve_resume_bundle(source_dir))
    assert "runtime_restore" not in _runtime(resumed_dir)


# ----------------------------------------------------------------- refusals


def test_runtime_restore_needs_resume_from(tmp_path):
    _source_config, source_dir = _interrupted(tmp_path, "interrupted")
    config = _config(tmp_path, "fresh", max_generations=4)
    plan = _plan(tmp_path, source_dir, config)
    with pytest.raises(EvolveResumeError) as info:
        _run(tmp_path, config, runtime_restore=plan)
    assert info.value.code == "runtime_restore_without_resume"
    assert not (Path(config.log_dir) / "fresh").exists()


def test_runtime_restore_type_is_checked(tmp_path):
    with pytest.raises(TypeError):
        _run(tmp_path, _config(tmp_path, "typed", max_generations=1), runtime_restore={})


def test_plan_for_another_source_run_is_refused(tmp_path):
    _c1, first_dir = _interrupted(tmp_path, "first")
    _c2, second_dir = _interrupted(tmp_path, "second")
    plan = _plan(tmp_path, first_dir, _config(tmp_path, "resumed", max_generations=4))
    with pytest.raises(RuntimeRestoreTamperError) as info:
        _resume(tmp_path, "resumed", load_evolve_resume_bundle(second_dir), runtime_restore=plan)
    assert info.value.code == "plan_source_mismatch"


def test_checkpoint_changed_after_planning_is_refused(tmp_path):
    _c, source_dir = _interrupted(tmp_path, "interrupted")
    _c2, other_dir = _interrupted(tmp_path, "other", interrupt_at=6)
    plan = _plan(tmp_path, source_dir, _config(tmp_path, "resumed", max_generations=4))
    stale = dataclasses.replace(
        plan, checkpoint=load_controller_checkpoint(controller_checkpoint_path(other_dir))
    )
    with pytest.raises(RuntimeRestoreTamperError) as info:
        _resume(tmp_path, "resumed", load_evolve_resume_bundle(source_dir), runtime_restore=stale)
    assert info.value.code == "plan_checkpoint_mismatch"


def test_changed_problem_is_refused_before_any_state_is_read(tmp_path):
    _c, source_dir = _interrupted(tmp_path, "interrupted")
    problem = _problem(tmp_path)
    (Path(problem.problem_dir) / "notes.md").write_bytes(b"A new fictional problem file.\n")
    checkpoint = controller_checkpoint_path(source_dir)
    checkpoint.write_bytes(b"{not json")
    with pytest.raises(RuntimeRestoreIncompatibleError) as info:
        _plan(tmp_path, source_dir, _config(tmp_path, "resumed", max_generations=4))
    assert info.value.code == "problem_hash_mismatch"


def test_changed_metric_schema_is_refused(tmp_path):
    _c, source_dir = _interrupted(tmp_path, "interrupted")
    problem = _problem(tmp_path)
    schema = json.loads(json.dumps(problem.objective_schema()))
    schema["metrics"][0]["direction"] = "minimize"
    with pytest.raises(RuntimeRestoreIncompatibleError) as info:
        plan_runtime_restore(
            source_dir,
            _config(tmp_path, "resumed", max_generations=4),
            objective_schema=schema,
            problem_dir=problem.problem_dir,
        )
    assert info.value.code == "metric_schema_mismatch"


def test_changed_backend_count_is_refused(tmp_path):
    source_config, source_dir = _interrupted(tmp_path, "interrupted")
    backends = list(source_config.backends)
    config = _config(tmp_path, "resumed", max_generations=4, backends=backends + backends)
    with pytest.raises(RuntimeRestoreIncompatibleError) as info:
        _plan(tmp_path, source_dir, config)
    assert info.value.code == "backend_count_mismatch"


def test_tampered_checkpoint_is_refused(tmp_path):
    _c, source_dir = _interrupted(tmp_path, "interrupted")
    path = controller_checkpoint_path(source_dir)
    record = json.loads(path.read_text(encoding="utf-8"))
    record["payload"]["budget"]["counters"]["evaluations"] += 3
    path.write_bytes(json.dumps(record).encode("utf-8"))
    with pytest.raises(RuntimeRestoreTamperError) as info:
        _plan(tmp_path, source_dir, _config(tmp_path, "resumed", max_generations=4))
    assert info.value.code == "checkpoint_payload_digest_mismatch"


def test_missing_archive_evidence_is_refused(tmp_path):
    _c, source_dir = _interrupted(tmp_path, "interrupted")
    _edit_runtime(source_dir, lambda runtime: runtime.pop("history"))
    with pytest.raises(RuntimeRestoreTamperError) as info:
        _plan(tmp_path, source_dir, _config(tmp_path, "resumed", max_generations=4))
    assert info.value.code == "archive_unverified"
