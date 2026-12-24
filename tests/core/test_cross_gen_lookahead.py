"""Cross-generation lookahead pipelining (issue #282).

Every run here uses a fake in-process LLM and the local characterization
problem. No model requests are made. Overlap is forced with events, never with
wall-clock sleeps, so the assertions do not depend on machine speed.
"""
from __future__ import annotations

import json
import shutil
import threading
from pathlib import Path
from unittest.mock import patch

import pytest

import libreevolve.core.loop as loop_module
from libreevolve.core.archive_event_replay import ArchiveEventReplayEngine
from libreevolve.core.candidate import CandidateWorkspace
from libreevolve.core.config import Config, ConfigError, MAX_ASYNC_GENERATION_WINDOW
from libreevolve.core.evaluator import CascadeEvaluator, EvaluationResult
from libreevolve.core.lookahead import (
    BARRIER_REASON_ASYNC_EVALUATION_DISABLED,
    BARRIER_REASON_DETAILED_EVALUATOR_BUDGET,
    CROSS_GENERATION_LOOKAHEAD_SCHEMA,
    CrossGenerationLookahead,
    effective_generation_window,
    lookahead_barrier_reason,
)
from libreevolve.core.replay_audit import audit_replay_pair
from tests.core.test_loop_characterization import DIFF, _config, _FakeLLM, _problem

RESPONSES = (
    DIFF,
    "<<<SEARCH\nx=2\n===\nx=3\n>>>REPLACE",
    "<<<SEARCH\nx=1\n===\nx=4\n>>>REPLACE",
    "<<<SEARCH\nx=1\n===\nx=5\n>>>REPLACE",
)
PROPOSALS = 2
GENERATIONS = 3
EVENT_TIMEOUT_SEC = 60.0


def _run_config(work: Path, name: str, **overrides) -> Config:
    values = {
        "max_generations": GENERATIONS,
        "proposals_per_generation": PROPOSALS,
        "seed": 1234,
        "n_islands": 2,
        "migration_interval": 1,
        "max_evaluations": 50,
        "max_llm_calls": 50,
        "max_llm_provider_attempts": 50,
    }
    values.update(overrides)
    if values.get("async_generation_window", 1) > 1:
        values.setdefault("async_candidate_evaluation", True)
    return _config(work, name, **values)


def _jsonl(path: Path) -> list[dict]:
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line]


def _manifest_runtime(run_dir: Path) -> dict:
    return json.loads((run_dir / "manifest.json").read_text(encoding="utf-8"))["runtime"]


class _OverlapProbe:
    """Forces the first worker evaluation to span the next generation's sampling.

    The evaluation signals that it started, the third LLM call (generation 1,
    proposal 0) waits for that signal and then releases the evaluation. So the
    evaluation of a generation-0 candidate starts before generation 1 samples
    and finishes after generation 1 sampling began.
    """

    def __init__(self) -> None:
        self.evaluation_started = threading.Event()
        self.next_generation_sampling = threading.Event()
        self.timed_out: list[str] = []
        self._lock = threading.Lock()
        self._probed = False

    def claim(self) -> bool:
        if threading.current_thread() is threading.main_thread():
            return False
        with self._lock:
            if self._probed:
                return False
            self._probed = True
            return True

    def evaluator_class(self):
        probe = self

        class _DelayedEvaluator(CascadeEvaluator):
            def evaluate(self, workspace, diff_error=None):
                if probe.claim():
                    probe.evaluation_started.set()
                    if not probe.next_generation_sampling.wait(EVENT_TIMEOUT_SEC):
                        probe.timed_out.append("next_generation_sampling")
                return super().evaluate(workspace, diff_error=diff_error)

        return _DelayedEvaluator

    def llm(self) -> _FakeLLM:
        probe = self

        class _ProbeLLM(_FakeLLM):
            def generate(self, prompt, role="mutation"):
                if len(self.call_history) == PROPOSALS:
                    if not probe.evaluation_started.wait(EVENT_TIMEOUT_SEC):
                        probe.timed_out.append("evaluation_started")
                    probe.next_generation_sampling.set()
                return super().generate(prompt, role=role)

        return _ProbeLLM(responses=RESPONSES)


def _evolve(work: Path, problem, destination: Path, *, probe: _OverlapProbe | None = None, **overrides):
    runs = work / "runs"
    if runs.exists():
        shutil.rmtree(runs)
    config = _run_config(work, "lookahead", **overrides)
    llm = probe.llm() if probe is not None else _FakeLLM(responses=RESPONSES)
    with patch.object(loop_module, "build_llm", return_value=llm):
        if probe is not None:
            with patch.object(loop_module, "CascadeEvaluator", probe.evaluator_class()):
                loop_module.evolve(problem, config)
        else:
            loop_module.evolve(problem, config)
    shutil.move(str(runs / "lookahead"), str(destination))
    return config, destination


@pytest.fixture(scope="module")
def runs(tmp_path_factory) -> dict:
    base = tmp_path_factory.mktemp("lookahead")
    work = base / "work"
    problem = _problem(work)
    probe = _OverlapProbe()
    config, window2 = _evolve(
        work, problem, base / "window2", probe=probe, async_generation_window=2
    )
    _, window2_again = _evolve(
        work, problem, base / "window2_again", probe=_OverlapProbe(), async_generation_window=2
    )
    _, window1 = _evolve(work, problem, base / "window1")
    return {
        "config": config,
        "probe": probe,
        "window2": window2,
        "window2_again": window2_again,
        "window1": window1,
    }


# Config ----------------------------------------------------------------------


def test_default_window_is_one_and_keeps_the_barrier():
    config = Config()
    assert config.async_generation_window == 1
    assert effective_generation_window(config) == 1
    assert lookahead_barrier_reason(config) is None


@pytest.mark.parametrize("value", [0, -1, True, 2.0, "2", None, MAX_ASYNC_GENERATION_WINDOW + 1])
def test_window_must_be_a_bounded_integer_at_least_one(value):
    with pytest.raises(ConfigError, match="async_generation_window"):
        Config(async_generation_window=value)


def test_window_times_proposals_is_bounded_by_queue_capacity():
    with pytest.raises(ConfigError, match="async_generation_window \\* proposals_per_generation"):
        Config(
            async_generation_window=2,
            async_candidate_evaluation=True,
            proposals_per_generation=4000,
        )
    Config(async_generation_window=1, proposals_per_generation=4000)


@pytest.mark.parametrize(
    "field,value",
    [
        ("max_evaluator_seconds", 30.0),
        ("max_evaluator_subprocess_attempts", 10),
        ("max_evaluator_stage_samples", 10),
        ("max_evaluator_retry_attempts", 3),
        ("max_evaluator_timeouts", 1),
        ("max_evaluator_sample_budget_exhaustions", 1),
        ("max_evaluator_stage_budget_exhaustions", 1),
    ],
)
def test_detailed_evaluator_budgets_force_the_generation_barrier(field, value):
    config = Config(async_generation_window=3, async_candidate_evaluation=True, **{field: value})
    assert lookahead_barrier_reason(config) == BARRIER_REASON_DETAILED_EVALUATOR_BUDGET
    assert effective_generation_window(config) == 1


def test_max_evaluations_alone_allows_lookahead():
    config = Config(async_generation_window=3, async_candidate_evaluation=True, max_evaluations=10)
    assert effective_generation_window(config) == 3
    assert lookahead_barrier_reason(config) is None


def test_window_above_one_needs_an_async_flag():
    with pytest.raises(ConfigError, match="requires async_llm_sampling or"):
        Config(async_generation_window=2)


def test_async_sampling_alone_keeps_the_barrier():
    # Sampling stays on the calling thread; lookahead needs async evaluation.
    config = Config(async_generation_window=2, async_llm_sampling=True)
    assert lookahead_barrier_reason(config) == BARRIER_REASON_ASYNC_EVALUATION_DISABLED
    assert effective_generation_window(config) == 1


# Pipeline unit behaviour -----------------------------------------------------


class _TickClock:
    def __init__(self) -> None:
        self._value = 0.0
        self._lock = threading.Lock()

    def __call__(self) -> float:
        with self._lock:
            self._value += 1.0
            return self._value


def _workspace(code: str) -> CandidateWorkspace:
    return CandidateWorkspace.from_code(code)


def _result(score: float) -> EvaluationResult:
    return EvaluationResult(fitness=score, metrics={"score": score}, is_valid=True)


def test_pipeline_reports_overlap_with_a_delayed_evaluator():
    started = threading.Event()
    release = threading.Event()

    def evaluate(workspace, diff_error):
        if "gen0" in workspace.code:
            started.set()
            assert release.wait(EVENT_TIMEOUT_SEC)
        return _result(0.5)

    pipeline = CrossGenerationLookahead(
        evaluate, window=2, proposals_per_generation=1, clock=_TickClock()
    )
    try:
        pipeline.mark_sampling(0)
        pipeline.submit(
            order=0, generation=0, payload="a",
            workspace=_workspace("gen0 = 1\n"), candidate_id="cand-a",
        )
        assert started.wait(EVENT_TIMEOUT_SEC)
        # Generation 1 samples while generation 0 is still being evaluated.
        assert list(pipeline.drain_for_sampling(1)) == []
        pipeline.mark_sampling(1)
        pipeline.submit(
            order=1, generation=1, payload="b",
            workspace=_workspace("gen1 = 1\n"), candidate_id="cand-b",
        )
        release.set()
        drained = list(pipeline.drain_for_sampling(2))
        assert [item.payload for item in drained] == ["a"]
        drained += list(pipeline.drain_all())
    finally:
        pipeline.close()
    assert [item.payload for item in drained] == ["a", "b"]
    telemetry = pipeline.telemetry()
    assert telemetry["schema"] == CROSS_GENERATION_LOOKAHEAD_SCHEMA
    assert telemetry["observed_overlap"] is True
    overlap = telemetry["cross_generation_overlap"]
    assert overlap["overlapping_pairs"] >= 1
    assert overlap["overlap_seconds"] > 0
    assert overlap["generations_with_overlap"] == [0]
    assert telemetry["lookahead_proposals"] == 1
    assert telemetry["max_generations_in_flight"] == 2
    assert telemetry["admitted_candidates"] == 2
    assert telemetry["abandoned_pending_candidates"] == 0


def test_pipeline_releases_resolved_and_evaluated_entries_in_submission_order():
    pipeline = CrossGenerationLookahead(
        lambda workspace, diff_error: _result(0.25),
        window=2,
        proposals_per_generation=3,
    )
    try:
        pipeline.submit(order=0, generation=0, payload=0, workspace=_workspace("a=0\n"), candidate_id="c0")
        pipeline.submit(order=1, generation=0, payload=1, resolved=_result(0.9))
        pipeline.submit(order=2, generation=0, payload=2, workspace=_workspace("a=2\n"), candidate_id="c2")
        assert pipeline.pending_evaluator_reservations() == 2
        pipeline.submit(order=3, generation=1, payload=3, workspace=_workspace("a=3\n"), candidate_id="c3")
        assert [item.payload for item in pipeline.drain_through(0)] == [0, 1, 2]
        assert pipeline.pending_count == 1
        assert [item.payload for item in pipeline.drain_all()] == [3]
    finally:
        pipeline.close()
    with pytest.raises(ValueError, match="increasing order"):
        fresh = CrossGenerationLookahead(
            lambda workspace, diff_error: _result(0.1), window=2, proposals_per_generation=1
        )
        try:
            fresh.submit(order=5, generation=0, payload=None, resolved=_result(0.1))
            fresh.submit(order=5, generation=0, payload=None, resolved=_result(0.1))
        finally:
            fresh.close()


def test_pipeline_reraises_the_original_evaluator_exception_at_admission():
    class _Boom(RuntimeError):
        pass

    def evaluate(workspace, diff_error):
        raise _Boom("evaluator exploded")

    pipeline = CrossGenerationLookahead(evaluate, window=2, proposals_per_generation=1)
    pipeline.submit(order=0, generation=0, payload=None, workspace=_workspace("a=1\n"), candidate_id="c0")
    with pytest.raises(_Boom, match="evaluator exploded"):
        list(pipeline.drain_all())
    pipeline.close()


def test_pipeline_counts_abandoned_candidates_on_cancelled_close():
    release = threading.Event()

    def evaluate(workspace, diff_error):
        release.wait(EVENT_TIMEOUT_SEC)
        return _result(0.1)

    pipeline = CrossGenerationLookahead(evaluate, window=2, proposals_per_generation=2)
    pipeline.submit(order=0, generation=0, payload=None, workspace=_workspace("a=1\n"), candidate_id="c0")
    pipeline.submit(order=1, generation=0, payload=None, workspace=_workspace("a=2\n"), candidate_id="c1")
    release.set()
    pipeline.close(cancel_pending=True)
    assert pipeline.telemetry()["abandoned_pending_candidates"] == 2


@pytest.mark.parametrize("window", [1, MAX_ASYNC_GENERATION_WINDOW + 1, True])
def test_pipeline_rejects_windows_outside_the_lookahead_range(window):
    with pytest.raises(ValueError, match="lookahead window"):
        CrossGenerationLookahead(
            lambda workspace, diff_error: _result(0.1),
            window=window,
            proposals_per_generation=1,
        )


# Real run loop ---------------------------------------------------------------


def test_run_loop_records_nonzero_cross_generation_overlap(runs):
    probe = runs["probe"]
    assert probe.timed_out == []
    runtime = _manifest_runtime(runs["window2"])
    assert runtime["status"] == "completed"
    telemetry = runtime["controller_telemetry"]["cross_generation_lookahead"]
    assert telemetry["schema"] == CROSS_GENERATION_LOOKAHEAD_SCHEMA
    assert telemetry["configured_window"] == telemetry["effective_window"] == 2
    assert telemetry["evaluation_workers"] == 1
    assert telemetry["observed_overlap"] is True
    overlap = telemetry["cross_generation_overlap"]
    assert overlap["overlapping_pairs"] >= 1
    assert overlap["overlap_seconds"] > 0
    assert 0 in overlap["generations_with_overlap"]
    assert telemetry["lookahead_proposals"] > 0
    assert telemetry["max_generations_in_flight"] == 2
    assert telemetry["submitted_candidates"] == GENERATIONS * PROPOSALS
    assert telemetry["admitted_candidates"] == telemetry["submitted_candidates"]
    assert telemetry["abandoned_pending_candidates"] == 0
    controller_state = runtime["history"]["controller_state"]
    assert controller_state["pending_work"]["pending_archive_admissions"] == 0


def test_default_window_writes_no_lookahead_telemetry(runs):
    assert "controller_telemetry" not in _manifest_runtime(runs["window1"])


def test_replay_run_dir_verifies_a_lookahead_run(runs):
    engine = ArchiveEventReplayEngine(runs["config"], metric_order=["score"])
    report = engine.replay_run_dir(runs["window2"])
    assert report["status"] == "verified"


def test_lookahead_runs_are_reproducible_under_the_same_seed(runs):
    report = audit_replay_pair(runs["window2"], runs["window2_again"])
    # Overlap timing is measured, not replayed; everything else must match.
    findings = [
        finding.to_record()
        for finding in report.findings
        if not finding.to_record()["path"].startswith("/0/runtime/controller_telemetry/")
    ]
    assert findings == []
    assert report.digests_match
    left = _jsonl(runs["window2"] / "archive_events.jsonl")
    right = _jsonl(runs["window2_again"] / "archive_events.jsonl")
    assert left == right


def _generated_generation_by_id(run_dir: Path) -> dict[str, tuple[int, int]]:
    order = {}
    for row in _jsonl(run_dir / "history.jsonl"):
        batch = row.get("metadata", {}).get("proposal_batch")
        if isinstance(batch, dict):
            order[row["id"]] = (row["metadata"]["loop_generation_index"], batch["loop_proposal_index"])
    return order


def test_admission_follows_global_submission_order(runs):
    order = _generated_generation_by_id(runs["window2"])
    admitted = [
        order[row["program_id"]][1]
        for row in _jsonl(runs["window2"] / "archive_events.jsonl")
        if row["event_type"] == "admission" and row["program_id"] in order
    ]
    assert admitted == sorted(admitted)
    assert len(admitted) == GENERATIONS * PROPOSALS


def test_migration_interval_is_preserved_at_generation_boundaries(runs):
    def migration_layout(run_dir: Path) -> list[tuple[str, int | None]]:
        order = _generated_generation_by_id(run_dir)
        layout = []
        for row in _jsonl(run_dir / "archive_events.jsonl"):
            if row["event_type"] == "admission":
                generation = order.get(row["program_id"], (None,))[0]
                layout.append(("admission", generation))
            else:
                layout.append(("migration", None))
        return layout

    lookahead = migration_layout(runs["window2"])
    serial = migration_layout(runs["window1"])
    assert [kind for kind, _ in lookahead].count("migration") == [
        kind for kind, _ in serial
    ].count("migration")
    # Every migration happens after its generation's admissions and before
    # any admission of a later generation.
    assert [kind for kind, _ in lookahead].count("migration") > 0
    last_generation = None
    migrated_through = None
    for kind, generation in lookahead:
        if kind == "migration":
            migrated_through = last_generation
        elif generation is not None:
            assert last_generation is None or generation >= last_generation
            assert migrated_through is None or generation > migrated_through
            last_generation = generation


def test_barrier_fallback_is_recorded_for_detailed_evaluator_budgets(tmp_path):
    problem = _problem(tmp_path)
    config = _run_config(
        tmp_path,
        "fallback",
        max_generations=1,
        async_generation_window=3,
        max_evaluator_subprocess_attempts=100,
    )
    with patch.object(loop_module, "build_llm", return_value=_FakeLLM(responses=RESPONSES)):
        loop_module.evolve(problem, config)
    runtime = _manifest_runtime(tmp_path / "runs" / "fallback")
    telemetry = runtime["controller_telemetry"]["cross_generation_lookahead"]
    assert telemetry["status"] == "generation_barrier_fallback"
    assert telemetry["effective_window"] == 1
    assert telemetry["barrier_reason"] == BARRIER_REASON_DETAILED_EVALUATOR_BUDGET
    assert telemetry["barrier_budget_fields"] == ["max_evaluator_subprocess_attempts"]
    assert telemetry["observed_overlap"] is False


def test_max_evaluations_is_reserved_exactly_with_lookahead(tmp_path):
    problem = _problem(tmp_path)
    limit = 4  # one seed evaluation plus three candidate evaluations
    config = _run_config(
        tmp_path, "reserved", max_evaluations=limit, async_generation_window=3
    )
    with patch.object(loop_module, "build_llm", return_value=_FakeLLM(responses=RESPONSES)):
        loop_module.evolve(problem, config)
    runtime = _manifest_runtime(tmp_path / "runs" / "reserved")
    assert runtime["consumed"]["evaluations"] <= limit
    assert runtime["stop_reason"] == "max_evaluations"
    telemetry = runtime["controller_telemetry"]["cross_generation_lookahead"]
    assert telemetry["abandoned_pending_candidates"] == 0


def test_worker_evaluator_failure_aborts_with_the_original_exception(tmp_path):
    class _EvaluatorCrash(RuntimeError):
        pass

    class _CrashingEvaluator(CascadeEvaluator):
        def evaluate(self, workspace, diff_error=None):
            if threading.current_thread() is not threading.main_thread():
                raise _EvaluatorCrash("worker evaluation crashed")
            return super().evaluate(workspace, diff_error=diff_error)

    problem = _problem(tmp_path)
    config = _run_config(tmp_path, "crash", max_generations=2, async_generation_window=2)
    with patch.object(loop_module, "build_llm", return_value=_FakeLLM(responses=RESPONSES)):
        with patch.object(loop_module, "CascadeEvaluator", _CrashingEvaluator):
            with pytest.raises(_EvaluatorCrash, match="worker evaluation crashed"):
                loop_module.evolve(problem, config)
    runtime = _manifest_runtime(tmp_path / "runs" / "crash")
    assert runtime["status"] == "aborted"
    assert runtime["abort"]["exception_type"] == "_EvaluatorCrash"
    telemetry = runtime["controller_telemetry"]["cross_generation_lookahead"]
    assert telemetry["status"] == "lookahead_pipeline"
    assert telemetry["abandoned_pending_candidates"] >= 1
