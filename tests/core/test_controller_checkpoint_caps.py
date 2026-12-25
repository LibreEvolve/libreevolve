"""Hard-limit regressions for ``CheckpointedGenerationController`` (Refs #284).

The installed controller of #606 charged 10 evaluations against
``max_evaluations=7``: the cap was compared with *admitted* results only, so
a whole generation of proposals was submitted before any of them counted.
These offline tests count PHYSICAL work (real evaluator and proposal
invocations) next to the CHARGED ``RunBudget`` counters, for evaluations and
LLM calls, at limits inside a generation, at an exact boundary, during
seeding, across resume, after an abrupt exit before a result was flushed, and
table-driven over every consumable hard limit the controller declares.

No network, model or subprocess calls: the LLM is a deterministic function and
the evaluator a pure scorer with synthetic accounting metadata.
"""

from __future__ import annotations

from pathlib import Path
import random
import shutil
import threading

import pytest

from libreevolve.core.budget import RunBudget
from libreevolve.core.candidate import CandidateWorkspace
from libreevolve.core.config import Config
from libreevolve.core.controller_checkpoint import (
    CONTROLLER_EVALUATION_ATTEMPTS_PER_SUBMISSION,
    CONTROLLER_HARD_LIMITS,
    CheckpointedGenerationController,
    controller_checkpoint_path,
    load_controller_checkpoint,
)
from libreevolve.core.database import ProgramDatabase
from libreevolve.core.evaluator import (
    EvaluationResult,
    EvaluationStageResult,
    evaluation_accounting,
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
SEEDS = [CandidateWorkspace.from_code(f"x = {value}\n") for value in (11, 42)]

# Synthetic per-evaluation work: three subprocess attempts (two retries), one
# configured stage sample, one timeout, one sample- and one stage-budget
# exhaustion, and a quarter second of evaluator time.
EVAL_ELAPSED = 0.25
EVAL_METADATA = {
    "stage": {"stage_index": 0},
    "attempts": [
        {"error": "timeout"},
        {"error": "sample_budget_exhausted"},
        {"error": "stage_budget_exhausted"},
    ],
}
# Synthetic per-proposal LLM work.
LLM_USAGE = {
    "llm_provider_attempts": 2,
    "llm_tokens": 100,
    "llm_cost_microusd": 50,
    "llm_seconds": 0.5,
}


class SimulatedCrash(BaseException):
    """Stands in for a process interruption (not an ``Exception``)."""


class CountingLLM:
    """Deterministic proposal function that records every physical call."""

    def __init__(self, crash_at_step: int | None = None, before_step=None) -> None:
        self.crash_at_step = crash_at_step
        self.before_step = before_step
        self.steps: list[int] = []

    def __call__(self, parent, step: int) -> CandidateWorkspace:
        if self.before_step is not None:
            self.before_step(step)
        self.steps.append(step)
        if step == self.crash_at_step:
            raise SimulatedCrash(f"interrupted at step {step}")
        value = (sum(map(ord, parent.code)) * 31 + step * 17) % 997
        return CandidateWorkspace.from_code(f"x = {value}\n# step {step}\n")


class CountingEvaluator:
    """Always-valid fast evaluator that counts physical invocations."""

    def __init__(self) -> None:
        self.calls: list[str] = []
        self._lock = threading.Lock()
        self.hooks: dict[str, tuple[threading.Event, threading.Event, threading.Event]] = {}

    def __call__(self, workspace: CandidateWorkspace, diff_error: object) -> EvaluationResult:
        with self._lock:
            self.calls.append(workspace.code)
        hook = next(
            (events for marker, events in self.hooks.items() if marker in workspace.code),
            None,
        )
        if hook is not None:
            started, release, finished = hook
            started.set()
            assert release.wait(timeout=30), "test never released the evaluator"
        value = int(workspace.code.split("=")[1].split()[0])
        score = (value % 100) / 100.0
        result = EvaluationResult(
            fitness=score,
            metrics={"score": score},
            is_valid=True,
            stages=[EvaluationStageResult(name="stage1", passed=True, score=score)],
            elapsed_sec=EVAL_ELAPSED,
            metadata=dict(EVAL_METADATA),
        )
        if hook is not None:
            hook[2].set()
        return result


PER_EVAL = {
    "evaluator_seconds": EVAL_ELAPSED,
    **{
        f"evaluator_{key}": value
        for key, value in {
            "subprocess_attempts": 3,
            "stage_samples": 1,
            "retry_attempts": 2,
            "timeouts": 1,
            "sample_budget_exhaustions": 1,
            "stage_budget_exhaustions": 1,
        }.items()
    },
}


def test_synthetic_accounting_matches_declared_per_evaluation_work():
    result = CountingEvaluator()(SEEDS[0], None)
    accounting = evaluation_accounting(result)
    assert accounting["subprocess_attempts"] == PER_EVAL["evaluator_subprocess_attempts"]
    assert accounting["configured_stage_samples"] == PER_EVAL["evaluator_stage_samples"]
    assert accounting["retry_attempts"] == PER_EVAL["evaluator_retry_attempts"]
    assert accounting["timeout_count"] == PER_EVAL["evaluator_timeouts"]
    assert accounting["sample_budget_exhaustions"] == 1
    assert accounting["stage_budget_exhaustions"] == 1


def _generous_config(tmp_path: Path, name: str, max_generations: int, **overrides) -> Config:
    values = {
        "log_dir": str(tmp_path / "logs"),
        "problem_name": name,
        "n_islands": 2,
        "migration_interval": 2,
        "seed": SEED,
        "max_generations": max_generations,
        "max_evaluations": 1000,
        "max_llm_calls": 1000,
        "max_llm_provider_attempts": 1000,
    }
    values.update(overrides)
    return Config(**values)


def _build(
    tmp_path: Path,
    name: str,
    *,
    max_generations: int = 3,
    proposals_per_generation: int = 4,
    worker_count: int = 2,
    config_overrides: dict | None = None,
    budget_overrides: dict | None = None,
    llm: CountingLLM | None = None,
    evaluator: CountingEvaluator | None = None,
    resume_from=None,
    evaluation_reservation: dict | None = None,
    llm_call_reservation: dict | None = None,
):
    config = _generous_config(tmp_path, name, max_generations, **(config_overrides or {}))
    rng = random.Random(SEED)
    db = ProgramDatabase(config, objective_schema=OBJECTIVE_SCHEMA, rng=rng)
    budget = RunBudget.from_config(config)
    for key, value in (budget_overrides or {}).items():
        setattr(budget, key, value)
    run_dir = Path(config.log_dir) / config.problem_name
    llm = llm or CountingLLM()
    evaluator = evaluator or CountingEvaluator()
    controller = CheckpointedGenerationController(
        database=db,
        rng=rng,
        budget=budget,
        propose=llm,
        evaluate=evaluator,
        seeds=SEEDS,
        checkpoint_path=controller_checkpoint_path(run_dir),
        max_generations=max_generations,
        proposals_per_generation=proposals_per_generation,
        worker_count=worker_count,
        run_identity={"problem": "fictional-controller-caps"},
        resume_from=resume_from,
        evaluation_reservation=evaluation_reservation,
        llm_call_reservation=llm_call_reservation,
    )
    return controller, budget, llm, evaluator, run_dir


def _uncertain_dispatches(checkpoint) -> int:
    """Pending candidates with an unresolved dispatch and no persisted result."""

    open_dispatch: set[str] = set()
    for event in checkpoint.journal:
        if event["kind"] == "dispatch":
            open_dispatch.add(event["candidate_id"])
        elif event["kind"] in {"dispatch_resolved", "admission", "seed"}:
            open_dispatch.discard(event["candidate_id"])
    return sum(
        1
        for item in checkpoint.pending
        if item.candidate_id in open_dispatch and item.result is None
    )


def _admissions(controller) -> list[dict]:
    return [event for event in controller.checkpoint().journal if event["kind"] == "admission"]


# ------------------------------------------------------------ evaluation cap


def test_reviewer_reproduction_never_exceeds_max_evaluations(tmp_path):
    """#606 charged 10 evaluations against a cap of 7 with no crash."""

    controller, budget, llm, evaluator, _ = _build(
        tmp_path,
        "repro",
        config_overrides={"max_llm_calls": 12, "max_evaluations": 7},
    )
    report = controller.run()

    assert len(evaluator.calls) == 7  # physical submissions
    assert budget.evaluations == 7  # charged
    assert budget.seed_evaluations == 2 and budget.candidate_evaluations == 5
    # No excess proposals or LLM calls were spent on work that could not run.
    assert len(llm.steps) == 5
    assert budget.llm_calls == 5
    assert report.stop_reason == "max_evaluations"
    assert report.evaluation_attempts == 7
    # Valid pending decisions were drained and admitted, not lost.
    assert len(_admissions(controller)) == 5
    assert controller.checkpoint().pending == ()


def test_cap_inside_a_generation_stops_mid_generation(tmp_path):
    controller, budget, llm, evaluator, _ = _build(
        tmp_path, "inside", config_overrides={"max_evaluations": 4}
    )
    report = controller.run()

    assert len(evaluator.calls) == budget.evaluations == 4
    assert llm.steps == [0, 1]
    assert report.steps_completed == 2
    assert report.generations_completed == 0
    assert report.stop_reason == "max_evaluations"
    assert len(_admissions(controller)) == 2


def test_cap_at_an_exact_generation_boundary(tmp_path):
    controller, budget, llm, evaluator, _ = _build(
        tmp_path, "boundary", config_overrides={"max_evaluations": 6}
    )
    report = controller.run()

    assert len(evaluator.calls) == budget.evaluations == 6
    assert llm.steps == [0, 1, 2, 3]
    assert budget.llm_calls == 4
    assert report.generations_completed == 1
    assert report.stop_reason == "max_evaluations"


def test_cap_during_seeding_spends_no_llm_call(tmp_path):
    controller, budget, llm, evaluator, _ = _build(
        tmp_path, "seeding", config_overrides={"max_evaluations": 1}
    )
    report = controller.run()

    assert len(evaluator.calls) == budget.evaluations == 1
    assert budget.seed_evaluations == 1
    assert llm.steps == []
    assert budget.llm_calls == 0
    assert report.stop_reason == "max_evaluations"


def test_llm_call_cap_counts_physical_proposals(tmp_path):
    controller, budget, llm, evaluator, _ = _build(
        tmp_path, "llm-cap", config_overrides={"max_llm_calls": 5}
    )
    report = controller.run()

    assert len(llm.steps) == budget.llm_calls == 5
    assert len(evaluator.calls) == budget.evaluations == 7
    assert report.stop_reason == "max_llm_calls"


def test_wider_worker_pool_still_respects_the_cap(tmp_path):
    controller, budget, llm, evaluator, _ = _build(
        tmp_path,
        "wide",
        worker_count=4,
        proposals_per_generation=6,
        config_overrides={"max_evaluations": 9},
    )
    controller.run()
    assert len(evaluator.calls) == budget.evaluations == 9
    assert len(llm.steps) == budget.llm_calls == 7


# ------------------------------------------------------------------- resume


def test_cap_holds_across_checkpoint_and_resume(tmp_path):
    overrides = {"max_llm_calls": 12, "max_evaluations": 7}
    first, _, llm1, eval1, run_dir = _build(
        tmp_path,
        "resume",
        config_overrides=overrides,
        llm=CountingLLM(crash_at_step=2),
    )
    with pytest.raises(SimulatedCrash):
        first.run()
    checkpoint = load_controller_checkpoint(
        controller_checkpoint_path(run_dir), run_fingerprint=first.run_fingerprint
    )
    uncertain = _uncertain_dispatches(checkpoint)

    second, budget, llm2, eval2, _ = _build(
        tmp_path, "resume-2", config_overrides=overrides, resume_from=checkpoint
    )
    report = second.run()

    physical_evaluations = len(eval1.calls) + len(eval2.calls)
    # The raising call at step 2 reached propose: it is physical and charged.
    physical_llm_calls = len(llm1.steps) + len(llm2.steps)
    assert physical_evaluations <= 7
    assert budget.evaluations == physical_evaluations
    assert physical_llm_calls <= 12
    assert budget.llm_calls == physical_llm_calls
    assert report.resumed and report.stop_reason == "max_evaluations"
    assert report.uncertain_evaluations_charged == uncertain
    assert report.uncertain_llm_calls_charged == 1


def test_resumed_run_at_cap_spends_nothing_more(tmp_path):
    overrides = {"max_evaluations": 6}
    first, _, _, _, run_dir = _build(tmp_path, "resume-done", config_overrides=overrides)
    first.run()
    checkpoint = load_controller_checkpoint(controller_checkpoint_path(run_dir))

    second, budget, llm, evaluator, _ = _build(
        tmp_path, "resume-done-2", config_overrides=overrides, resume_from=checkpoint
    )
    report = second.run()
    assert llm.steps == [] and evaluator.calls == []
    assert budget.evaluations == 6
    assert report.stop_reason == "max_evaluations"


def test_abrupt_exit_before_flush_reruns_unflushed_job_and_reserves_it(tmp_path):
    """A result finished in memory but never flushed is run again on resume.

    Persisted results are reused; unflushed ones are not. The resumed segment
    first journals each possibly-run job as ``lost`` and charges it, so
    physical work across both processes still fits ``max_evaluations`` and
    the charged counters equal the physical work.
    """

    overrides = {"max_evaluations": 7}
    evaluator = CountingEvaluator()
    started, release, finished = threading.Event(), threading.Event(), threading.Event()
    evaluator.hooks["# step 1\n"] = (started, release, finished)
    snapshot = tmp_path / "abrupt_exit_checkpoint.json"

    def before_step(step: int) -> None:
        if step == 2:
            assert started.wait(timeout=30)
            # The process "dies" here: only what was flushed so far survives.
            shutil.copyfile(first.checkpoint_path, snapshot)
            release.set()
            assert finished.wait(timeout=30)

    first, _, _, _, run_dir = _build(
        tmp_path,
        "abrupt",
        config_overrides=overrides,
        evaluator=evaluator,
        llm=CountingLLM(crash_at_step=2, before_step=before_step),
    )
    with pytest.raises(SimulatedCrash):
        first.run()
    physical_first = len(evaluator.calls)
    checkpoint = load_controller_checkpoint(snapshot)
    by_step = {item.step: item for item in checkpoint.pending}
    assert by_step[1].result is None  # finished in memory, never flushed
    uncertain = _uncertain_dispatches(checkpoint)
    assert uncertain >= 1

    resumed_eval = CountingEvaluator()
    second, budget, _, _, _ = _build(
        tmp_path,
        "abrupt-2",
        config_overrides=overrides,
        evaluator=resumed_eval,
        resume_from=checkpoint,
    )
    report = second.run()

    reran = [code for code in resumed_eval.calls if "# step 1\n" in code]
    assert len(reran) == 1  # the unflushed job ran a second time
    assert report.uncertain_evaluations_charged == uncertain
    physical_total = physical_first + len(resumed_eval.calls)
    assert physical_total <= 7
    # The lost first attempt is charged as consumed, so charged == physical.
    assert budget.evaluations == physical_total


# --------------------------------------------------------- failed attempts


def test_failed_evaluation_attempts_are_charged(tmp_path):
    class FailingEvaluator(CountingEvaluator):
        def __call__(self, workspace, diff_error):
            if "# step" in workspace.code:
                with self._lock:
                    self.calls.append(workspace.code)
                raise RuntimeError("synthetic evaluator failure")
            return super().__call__(workspace, diff_error)

    evaluator = FailingEvaluator()
    controller, budget, llm, _, _ = _build(
        tmp_path, "failing", config_overrides={"max_evaluations": 7}, evaluator=evaluator
    )
    report = controller.run()
    assert CONTROLLER_EVALUATION_ATTEMPTS_PER_SUBMISSION == 1
    assert len(evaluator.calls) == budget.evaluations == 7
    assert len(llm.steps) == 5
    assert report.evaluation_attempts == 7
    statuses = {event["status"] for event in _admissions(controller)}
    assert statuses == {"failed"}


# -------------------------------------------------- declared reservations


@pytest.mark.parametrize(
    "budget_overrides",
    [
        {"max_evaluator_seconds": 10.0},
        {"max_evaluator_retry_attempts": 10},
        {"max_llm_tokens": 1000},
        {"llm_role_seconds_limits": {"mutation": 3.0}},
    ],
)
def test_limits_without_a_declared_reservation_fail_closed(tmp_path, budget_overrides):
    with pytest.raises(ValueError, match="reservation"):
        _build(tmp_path, "undeclared", budget_overrides=budget_overrides)


def test_evaluation_overrunning_its_reservation_stops_new_work(tmp_path):
    controller, budget, llm, evaluator, _ = _build(
        tmp_path,
        "overrun",
        budget_overrides={"max_evaluator_retry_attempts": 100},
        evaluation_reservation={**PER_EVAL, "evaluator_retry_attempts": 1},
    )
    report = controller.run()
    assert report.stop_reason == "max_evaluator_retry_attempts"
    assert report.reservation_overruns == 1
    assert len(evaluator.calls) == 1  # the first seed overran; nothing else started
    assert llm.steps == []
    assert budget.evaluator_retry_attempts == 2 * len(evaluator.calls)


# ----------------------------------------------------- every declared limit


def test_controller_declares_fourteen_consumable_hard_limits():
    assert CONTROLLER_HARD_LIMITS == (
        "max_generations",
        "max_evaluations",
        "max_evaluator_seconds",
        "max_evaluator_subprocess_attempts",
        "max_evaluator_stage_samples",
        "max_evaluator_retry_attempts",
        "max_evaluator_timeouts",
        "max_evaluator_sample_budget_exhaustions",
        "max_evaluator_stage_budget_exhaustions",
        "max_llm_calls",
        "max_llm_provider_attempts",
        "max_llm_tokens",
        "max_llm_cost_microusd",
        "max_llm_seconds",
    )


# (limit, cap): every cap binds before the run shape (2 seeds + 3 x 4 proposals).
HARD_LIMIT_CASES = [
    ("max_generations", 2),
    ("max_evaluations", 7),
    ("max_evaluator_seconds", 1.75),
    ("max_evaluator_subprocess_attempts", 20),
    ("max_evaluator_stage_samples", 7),
    ("max_evaluator_retry_attempts", 13),
    ("max_evaluator_timeouts", 7),
    ("max_evaluator_sample_budget_exhaustions", 7),
    ("max_evaluator_stage_budget_exhaustions", 7),
    ("max_llm_calls", 5),
    ("max_llm_provider_attempts", 9),
    ("max_llm_tokens", 450),
    ("max_llm_cost_microusd", 260),
    ("max_llm_seconds", 2.5),
]


def _physical(limit: str, llm: CountingLLM, evaluator: CountingEvaluator, per_gen: int):
    evaluations = len(evaluator.calls)
    calls = len(llm.steps)
    if limit == "max_generations":
        return len({step // per_gen for step in llm.steps})
    if limit == "max_evaluations":
        return evaluations
    if limit == "max_llm_calls":
        return calls
    counter = limit.removeprefix("max_")
    if counter in PER_EVAL:
        return evaluations * PER_EVAL[counter]
    return calls * LLM_USAGE[counter]


@pytest.mark.parametrize("limit,cap", HARD_LIMIT_CASES, ids=[c[0] for c in HARD_LIMIT_CASES])
def test_every_hard_limit_bounds_physical_and_charged_work(tmp_path, limit, cap):
    assert {case[0] for case in HARD_LIMIT_CASES} == set(CONTROLLER_HARD_LIMITS)
    budget_overrides = {limit: cap}
    if limit == "max_generations":
        budget_overrides = {"max_generations": cap}
    controller, budget, llm, evaluator, _ = _build(
        tmp_path,
        f"limit-{limit}",
        budget_overrides=budget_overrides,
        evaluation_reservation=PER_EVAL,
        llm_call_reservation=LLM_USAGE,
    )
    report = controller.run()

    counter = "generations_started" if limit == "max_generations" else limit.removeprefix("max_")
    charged = budget.consumed_counters()[counter]
    physical = _physical(limit, llm, evaluator, per_gen=4)
    assert physical <= cap + 1e-9, (limit, physical, cap)
    assert charged <= cap + 1e-9, (limit, charged, cap)
    # The cap, not the run shape, ended the run, and it was spent close to full.
    assert report.stop_reason == limit
    assert report.reservation_overruns == 0
    # Charged equals physical for every counter the controller can observe.
    assert budget.evaluations == len(evaluator.calls)
    assert budget.llm_calls == len(llm.steps)
    assert controller.checkpoint().pending == ()


# ------------------------------------------------ provider-attempt semantics


def test_single_attempt_proposals_are_limited_by_calls_not_attempts(tmp_path):
    """With headroom on the run-wide attempt budget, 12 calls make 12 proposals."""

    controller, budget, llm, _, _ = _build(
        tmp_path,
        "attempts-headroom",
        max_generations=4,
        proposals_per_generation=3,
        config_overrides={"max_llm_calls": 12, "max_llm_provider_attempts": 12},
    )
    report = controller.run()
    assert len(llm.steps) == budget.llm_calls == 12
    assert budget.llm_provider_attempts == 12  # one attempt charged per call
    assert report.stop_reason == "max_generations"


def test_default_provider_attempt_budget_is_run_wide_like_the_loop(tmp_path):
    """``max_llm_provider_attempts`` is a cumulative RunBudget limit.

    ``evolve()`` checks it the same way (``budget_contract``), so the Config
    default of 3 ends a single-attempt run after three proposals there too.
    """

    controller, budget, llm, _, _ = _build(
        tmp_path,
        "attempts-default",
        config_overrides={"max_llm_calls": 12, "max_llm_provider_attempts": 3},
    )
    report = controller.run()
    assert len(llm.steps) == budget.llm_provider_attempts == 3
    assert report.stop_reason == "max_llm_provider_attempts"


def test_worst_case_three_attempts_per_call_never_exceeds_the_cap(tmp_path):
    controller, budget, llm, _, _ = _build(
        tmp_path,
        "attempts-worst",
        config_overrides={"max_llm_calls": 12, "max_llm_provider_attempts": 10},
        llm_call_reservation={"llm_provider_attempts": 3},
    )
    report = controller.run()
    physical_worst_case = 3 * len(llm.steps)
    assert len(llm.steps) == 3
    assert physical_worst_case <= 10
    assert budget.llm_provider_attempts == 9 <= 10
    assert report.stop_reason == "max_llm_provider_attempts"
