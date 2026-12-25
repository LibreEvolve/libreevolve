"""Stage dependency DAG scheduling and early pruning (offline)."""

from __future__ import annotations

import dataclasses
import json
import shutil
import tempfile
import threading
from pathlib import Path

import pytest

import libreevolve.core.evaluator as ev
from libreevolve.core.candidate import CandidateWorkspace
from libreevolve.core.compute_budget import EvaluatorResourceBudget, EvaluatorResourceCaps
from libreevolve.core.config import (
    SOFT_EVALUATOR_WORK_LIMITS,
    Config,
    ConfigError,
    _validate_eval_stages,
    soft_evaluator_work_limit_notice,
)
from libreevolve.core.evaluator import CascadeEvaluator, EvaluationResult, EvaluationStageResult
from libreevolve.core.stage_scheduler import (
    PRUNE_CANDIDATE_REJECTED,
    PRUNE_UPSTREAM_FAILED,
    STAGE_SCHEDULE_SCHEMA,
    StageGraph,
    StageGraphCycleError,
    StageGraphDependencyTypeError,
    StageGraphDuplicateNameError,
    StageGraphError,
    StageGraphLevelOrderError,
    StageGraphSelfLoopError,
    StageGraphUnknownDependencyError,
    StageScheduler,
    StageVerdict,
)
from libreevolve.problems.loader import Problem

BARRIER_TIMEOUT_SEC = 30.0


def _graph(*specs: dict) -> StageGraph:
    return StageGraph.from_stage_specs(list(specs))


class _StepClock:
    """Deterministic clock: every reading advances by one second."""

    def __init__(self) -> None:
        self.now = 0.0

    def __call__(self) -> float:
        value = self.now
        self.now += 1.0
        return value


# --- graph validation ---------------------------------------------------------


def test_stages_without_depends_on_form_the_linear_cascade():
    graph = _graph({"name": "a"}, {"name": "b"}, {"name": "c"})
    assert graph.is_linear is True
    assert graph.order == ("a", "b", "c")
    assert [node.depends_on for node in graph.nodes] == [(), ("a",), ("b",)]


def test_explicit_dependencies_build_a_dag_in_declaration_tie_order():
    graph = _graph(
        {"name": "smoke", "depends_on": []},
        {"name": "lint", "depends_on": []},
        {"name": "small", "depends_on": ["smoke"]},
        {"name": "full", "depends_on": ["small", "lint"]},
    )
    assert graph.is_linear is False
    assert graph.order == ("smoke", "lint", "small", "full")
    assert graph.descendants("smoke") == frozenset({"small", "full"})
    assert graph.descendants("full") == frozenset()


def test_dependency_may_point_at_a_later_declared_stage():
    graph = _graph(
        {"name": "full", "depends_on": ["smoke"]},
        {"name": "smoke", "depends_on": []},
    )
    assert graph.order == ("smoke", "full")


def test_self_loop_fails_closed():
    with pytest.raises(StageGraphSelfLoopError) as info:
        _graph({"name": "a", "depends_on": ["a"]})
    assert info.value.stage == "a"
    assert info.value.code == "stage_graph_self_loop"


def test_unknown_dependency_fails_closed():
    with pytest.raises(StageGraphUnknownDependencyError) as info:
        _graph({"name": "a"}, {"name": "b", "depends_on": ["syntax"]})
    assert (info.value.stage, info.value.dependency) == ("b", "syntax")


def test_cycle_fails_closed_and_names_the_cycle():
    with pytest.raises(StageGraphCycleError) as info:
        _graph(
            {"name": "root", "depends_on": []},
            {"name": "a", "depends_on": ["c"]},
            {"name": "b", "depends_on": ["a"]},
            {"name": "c", "depends_on": ["b"]},
        )
    cycle = info.value.cycle
    assert cycle[0] == cycle[-1]
    assert set(cycle) == {"a", "b", "c"}


def test_implicit_predecessor_can_close_a_cycle():
    with pytest.raises(StageGraphCycleError):
        _graph({"name": "a", "depends_on": ["b"]}, {"name": "b"})


@pytest.mark.parametrize(
    "depends_on", ["a", [1], [""], ["a", "a"], None, {"a": True}]
)
def test_malformed_depends_on_fails_closed(depends_on):
    with pytest.raises(StageGraphDependencyTypeError):
        _graph({"name": "a", "depends_on": []}, {"name": "b", "depends_on": depends_on})


def test_duplicate_stage_names_fail_closed():
    with pytest.raises(StageGraphDuplicateNameError):
        _graph({"name": "a"}, {"name": "a"})


def test_graph_errors_are_config_errors_raised_at_config_load():
    assert issubclass(StageGraphError, ConfigError)
    _validate_eval_stages(
        [{"name": "a", "depends_on": []}, {"name": "b", "depends_on": ["a"]}]
    )
    with pytest.raises(StageGraphCycleError):
        _validate_eval_stages(
            [{"name": "a", "depends_on": ["b"]}, {"name": "b", "depends_on": ["a"]}]
        )
    with pytest.raises(StageGraphUnknownDependencyError):
        _validate_eval_stages([{"name": "a", "depends_on": ["missing"]}])


def test_evaluator_construction_rejects_an_invalid_graph(problem):
    with pytest.raises(StageGraphSelfLoopError):
        CascadeEvaluator(problem, stages=[{"name": "a", "depends_on": ["a"]}])


# --- scheduler ----------------------------------------------------------------


def _recording_executor(failing: set[str] = frozenset()):
    calls: list[str] = []

    def execute(node):
        calls.append(node.name)
        return StageVerdict(passed=node.name not in failing, payload=node.name)

    return calls, execute


def test_sequential_schedule_records_wait_and_queue_depth():
    graph = _graph(
        {"name": "smoke", "depends_on": []},
        {"name": "lint", "depends_on": []},
        {"name": "full", "depends_on": ["smoke", "lint"]},
    )
    calls, execute = _recording_executor()
    outcome = StageScheduler(graph, clock=_StepClock()).run(execute)

    assert outcome.passed is True
    assert calls == ["smoke", "lint", "full"]
    telemetry = outcome.telemetry()
    assert telemetry["schema"] == STAGE_SCHEDULE_SCHEMA
    assert telemetry["execution_order"] == calls
    assert telemetry["early_pruned_count"] == 0
    assert telemetry["max_queue_depth"] == 2
    stages = {record["name"]: record for record in telemetry["stages"]}
    assert stages["smoke"]["queue_depth"] == 2
    assert stages["lint"]["queue_depth"] == 1
    assert stages["full"]["queue_depth"] == 1
    # lint was ready from the start but waited while smoke ran.
    assert stages["lint"]["wait_sec"] > stages["smoke"]["wait_sec"]
    assert all(record["status"] == "passed" for record in stages.values())


def test_failure_prunes_downstream_and_pending_stages_without_running_them():
    graph = _graph(
        {"name": "smoke", "depends_on": []},
        {"name": "gate", "depends_on": ["smoke"]},
        {"name": "side", "depends_on": ["smoke"]},
        {"name": "full", "depends_on": ["gate"]},
        {"name": "report", "depends_on": ["full", "side"]},
    )
    calls, execute = _recording_executor(failing={"gate"})
    outcome = StageScheduler(graph).run(execute)

    assert calls == ["smoke", "gate"]
    assert outcome.failed is not None and outcome.failed.name == "gate"
    assert outcome.pruned == ["side", "full", "report"]
    records = outcome.records
    assert records["full"].prune_reason == PRUNE_UPSTREAM_FAILED
    assert records["report"].prune_reason == PRUNE_UPSTREAM_FAILED
    assert records["side"].prune_reason == PRUNE_CANDIDATE_REJECTED
    assert {records[name].pruned_by for name in outcome.pruned} == {"gate"}
    assert records["gate"].pruned_downstream_count == 2
    assert records["gate"].pruned_speculative_count == 1
    telemetry = outcome.telemetry()
    assert telemetry["failed_stage"] == "gate"
    assert telemetry["early_pruned_count"] == 3
    assert telemetry["upstream_pruned_count"] == 2
    assert telemetry["speculative_pruned_count"] == 1
    assert telemetry["stages_executed"] == 2
    pruned = [r for r in telemetry["stages"] if r["status"] == "pruned"]
    assert all(r["wait_sec"] is None and r["elapsed_sec"] is None for r in pruned)


def test_ready_stages_overlap_when_concurrency_allows():
    graph = _graph(
        {"name": "a", "depends_on": []},
        {"name": "b", "depends_on": []},
        {"name": "join", "depends_on": ["a", "b"]},
    )
    barrier = threading.Barrier(2, timeout=BARRIER_TIMEOUT_SEC)
    lock = threading.Lock()
    active = 0
    peak = 0

    def execute(node):
        nonlocal active, peak
        with lock:
            active += 1
            peak = max(peak, active)
        if node.name in {"a", "b"}:
            barrier.wait()  # only returns when both roots run at once
        with lock:
            active -= 1
        return StageVerdict(passed=True)

    outcome = StageScheduler(graph, max_concurrent=2).run(execute)
    assert outcome.passed is True
    assert peak == 2
    assert outcome.telemetry()["execution_order"][-1] == "join"
    assert outcome.records["join"].queue_depth == 1


def test_concurrent_failure_prunes_downstream_while_running_sibling_finishes():
    graph = _graph(
        {"name": "bad", "depends_on": []},
        {"name": "slow", "depends_on": []},
        {"name": "after_bad", "depends_on": ["bad"]},
    )
    both_started = threading.Barrier(2, timeout=BARRIER_TIMEOUT_SEC)
    calls: list[str] = []
    lock = threading.Lock()

    def execute(node):
        with lock:
            calls.append(node.name)
        if node.name in {"bad", "slow"}:
            both_started.wait()
        return StageVerdict(passed=node.name != "bad")

    outcome = StageScheduler(graph, max_concurrent=2).run(execute)
    assert sorted(calls) == ["bad", "slow"]
    assert outcome.failed is not None and outcome.failed.name == "bad"
    assert outcome.records["slow"].status == "passed"
    assert outcome.records["after_bad"].prune_reason == PRUNE_UPSTREAM_FAILED


def test_executor_exception_propagates_unchanged():
    class Boom(RuntimeError):
        pass

    def execute(node):
        raise Boom(node.name)

    for workers in (1, 2):
        with pytest.raises(Boom):
            StageScheduler(_graph({"name": "a"}), max_concurrent=workers).run(execute)


def test_scheduler_rejects_bad_settings_and_verdicts():
    graph = _graph({"name": "a"})
    with pytest.raises(ValueError):
        StageScheduler(graph, max_concurrent=0)
    with pytest.raises(TypeError):
        StageScheduler(graph, max_concurrent=True)
    with pytest.raises(TypeError):
        StageScheduler(graph).run(lambda node: True)


# --- evaluator integration ------------------------------------------------------


STAGE_NAME_VALIDATOR = (
    "def evaluate(code, workspace, stage):\n"
    "    name = stage['name']\n"
    "    if name.startswith('bad'):\n"
    "        return {'score': 0.1, 'is_valid': True}\n"
    "    return {'score': 0.9, 'is_valid': True}\n"
)


@pytest.fixture
def problem():
    d = Path(tempfile.mkdtemp())
    (d / "validate.py").write_text(STAGE_NAME_VALIDATOR, encoding="utf-8")
    yield Problem(
        name="t",
        task_description="t",
        metrics=[{"name": "score", "primary": True, "bounds": [0.0, 1.0]}],
        primary_metric="score",
        primary_bounds=(0.0, 1.0),
        validate_path=d / "validate.py",
        initial_programs=[],
        problem_dir=d,
    )
    shutil.rmtree(d, ignore_errors=True)


def _budget() -> EvaluatorResourceBudget:
    return EvaluatorResourceBudget(EvaluatorResourceCaps(max_attempts=50))


def _ledger_stages(budget: EvaluatorResourceBudget) -> list[str]:
    seen: list[str] = []
    for record in budget.ledger:
        name = record.get("stage_name")
        if name is not None and name not in seen:
            seen.append(name)
    return seen


def test_dag_prunes_without_spending_downstream_budget(problem):
    budget = _budget()
    stages = [
        {"name": "cheap", "depends_on": []},
        {"name": "bad_gate", "depends_on": ["cheap"], "min_score": 0.5},
        {"name": "independent", "depends_on": ["cheap"]},
        {"name": "expensive", "depends_on": ["bad_gate"]},
    ]
    evaluator = CascadeEvaluator(problem, stages=stages, resource_budget=budget)
    result = evaluator.evaluate("x = 1\n", None)

    assert result.is_valid is False
    assert result.error == "stage_threshold_not_met"
    assert _ledger_stages(budget) == ["cheap", "bad_gate"]
    configured = result.metadata["configured_stage_results"]
    assert [r["name"] for r in configured] == ["cheap", "bad_gate"]
    assert configured[-1]["exit_reason"] == "below_threshold"
    exit_record = result.metadata["cascade_exit"]
    assert exit_record["stage"] == "bad_gate"
    assert exit_record["configured_stage_index"] == 1
    assert exit_record["configured_stages_run"] == 2
    assert exit_record["configured_stages_planned"] == 4
    assert exit_record["promoted_stage_count"] == 1
    schedule = result.metadata["stage_schedule"]
    assert schedule["schema"] == STAGE_SCHEDULE_SCHEMA
    assert schedule["failed_stage"] == "bad_gate"
    assert schedule["upstream_pruned_count"] == 1
    assert schedule["speculative_pruned_count"] == 1
    by_name = {r["name"]: r for r in schedule["stages"]}
    assert by_name["bad_gate"]["queue_depth"] == 2
    assert by_name["expensive"]["prune_reason"] == PRUNE_UPSTREAM_FAILED
    assert by_name["independent"]["prune_reason"] == PRUNE_CANDIDATE_REJECTED
    json.dumps(result.to_dict())


def test_dag_runs_every_stage_when_all_promote(problem):
    budget = _budget()
    stages = [
        {"name": "smoke", "depends_on": []},
        {"name": "lint", "depends_on": []},
        {"name": "full", "depends_on": ["smoke", "lint"]},
    ]
    evaluator = CascadeEvaluator(problem, stages=stages, resource_budget=budget)
    result = evaluator.evaluate("x = 1\n", None)

    assert result.is_valid is True and result.error is None
    assert _ledger_stages(budget) == ["smoke", "lint", "full"]
    assert result.metadata["cascade_exit"]["promoted_stage_count"] == 3
    assert result.metadata["cascade_exit"]["stage"] == "full"
    assert [s.name for s in result.stages] == ["syntax", "smoke", "lint", "full"]
    assert result.metadata["stage_schedule"]["early_pruned_count"] == 0


def test_linear_cascade_has_no_schedule_record_and_same_budget(problem):
    budget = _budget()
    stages = [{"name": "cheap"}, {"name": "bad_gate", "min_score": 0.5}, {"name": "expensive"}]
    result = CascadeEvaluator(problem, stages=stages, resource_budget=budget).evaluate(
        "x = 1\n", None
    )
    assert "stage_schedule" not in result.metadata
    assert result.error == "stage_threshold_not_met"
    assert _ledger_stages(budget) == ["cheap", "bad_gate"]


# --- characterization: linear cascade is byte-identical -------------------------
#
# ``_legacy_run_configured_stages`` is a verbatim copy of the linear loop on
# main before the scheduler hook; the hook must reproduce it exactly.

def _legacy_run_configured_stages(evaluator, workspace, syntax_stage):
    stages = [syntax_stage]
    configured_stage_results = []
    last = None
    for index, stage in enumerate(evaluator._stages):
        name = str(stage.get("name", f"stage_{index}"))
        result = evaluator._run_stage(workspace, stage, stage_index=index, stage_name=name)
        stages.extend(result.stages)
        last = result
        min_score = stage.get("min_score")
        threshold_result = ev._stage_threshold_result(
            result,
            min_score,
            stage.get("metric_thresholds"),
            stage,
        )
        threshold_passed = threshold_result["passed"]
        hypothesis_test_result = ev._stage_hypothesis_test_result(
            result,
            stage.get("hypothesis_test"),
        )
        gate_configured = "gate_policy" in stage
        statistical_gate_result = (
            result.metadata.get("statistical_gate") if gate_configured else None
        )
        # A configured gate without a recorded decision fails closed.
        gate_passed = not gate_configured or (
            isinstance(statistical_gate_result, dict)
            and statistical_gate_result.get("passed") is True
        )
        # Promotion needs a valid, error-free result: a valid result that
        # still carries an error code never promotes.
        passed = (
            result.is_valid
            and not result.error
            and threshold_passed
            and hypothesis_test_result["passed"]
            and gate_passed
        )
        configured_stage_results.append(
            ev._configured_stage_result_record(
                name=name,
                stage_index=index,
                result=result,
                min_score=min_score,
                threshold_passed=threshold_passed,
                threshold_result=threshold_result,
                hypothesis_test_result=hypothesis_test_result,
                passed=passed,
                statistical_gate_result=statistical_gate_result,
            )
        )
        if passed:
            configured_stage_results[-1]["exit_reason"] = ev.CASCADE_EXIT_PASSED
        if not passed:
            if result.error:
                stop_reason = result.error
            elif not result.is_valid:
                stop_reason = ev.STAGE_INVALID_ERROR
            elif not gate_passed:
                stop_reason = "statistical_gate_rejected"
            elif (
                hypothesis_test_result["configured"]
                and not hypothesis_test_result["passed"]
            ):
                stop_reason = "hypothesis_test_not_met"
            else:
                stop_reason = "stage_threshold_not_met"
            configured_stage_results[-1]["stop_reason"] = stop_reason
            configured_stage_results[-1]["exit_reason"] = ev.cascade_exit_category(
                stop_reason, is_valid=False
            )
            return ev.EvaluationResult(
                fitness=result.fitness,
                metrics=result.metrics,
                is_valid=False,
                stages=stages,
                stdout=result.stdout,
                stderr=result.stderr,
                error=stop_reason,
                elapsed_sec=sum(s.elapsed_sec for s in stages),
                metadata={
                    **result.metadata,
                    "stopped_at": name,
                    "configured_stage_results": configured_stage_results,
                },
            )
    assert last is not None
    last.stages = stages
    last.elapsed_sec = sum(s.elapsed_sec for s in stages)
    last.metadata["configured_stage_results"] = configured_stage_results
    return last


_SCENARIOS = {
    "all_pass": {},
    "threshold": {"b": {"score": 0.2}},
    "invalid": {"b": {"is_valid": False}},
    "error": {"a": {"error": "timeout"}},
    "valid_with_error": {"c": {"error": "subprocess_error"}},
    "held_out": {"b": {"error": "held_out_isolation_violation", "is_valid": False}},
}
_LINEAR_STAGES = [
    {"name": "a"},
    {"name": "b", "min_score": 0.5},
    {"name": "c", "metric_thresholds": {"score": {"min": 0.1}}},
]


def _fake_run_stage(overrides: dict):
    def run_stage(self, workspace, stage, stage_index, stage_name):
        spec = overrides.get(stage_name, {})
        score = spec.get("score", 0.8)
        is_valid = spec.get("is_valid", True)
        error = spec.get("error")
        return EvaluationResult(
            fitness=score,
            metrics={"score": score},
            is_valid=is_valid,
            stages=[
                EvaluationStageResult(
                    name=stage_name, passed=is_valid and error is None, score=score,
                    metrics={"score": score}, error=error, elapsed_sec=0.25,
                )
            ],
            stdout=f"out-{stage_name}",
            error=error,
            elapsed_sec=0.25,
            metadata={"stage": {"name": stage_name, "stage_index": stage_index}},
        )

    return run_stage


def _assembled(evaluator, runner, monkeypatch, overrides):
    monkeypatch.setattr(CascadeEvaluator, "_run_stage", _fake_run_stage(overrides))
    workspace = CandidateWorkspace.from_code("x = 1\n")
    result = runner(evaluator, workspace, EvaluationStageResult("syntax", True))
    result.metadata["cascade_exit"] = ev._cascade_exit_record(
        result, len(evaluator._stages)
    )
    return result


@pytest.mark.parametrize("scenario", sorted(_SCENARIOS))
def test_linear_cascade_is_byte_identical_to_legacy_loop(problem, monkeypatch, scenario):
    overrides = _SCENARIOS[scenario]
    evaluator = CascadeEvaluator(problem, stages=_LINEAR_STAGES)
    current = _assembled(
        evaluator, CascadeEvaluator._run_configured_stages, monkeypatch, overrides
    )
    legacy = _assembled(evaluator, _legacy_run_configured_stages, monkeypatch, overrides)
    assert json.dumps(current.to_dict()) == json.dumps(legacy.to_dict())


@pytest.mark.parametrize("scenario", sorted(_SCENARIOS))
def test_explicit_chain_dag_matches_linear_cascade(problem, monkeypatch, scenario):
    overrides = _SCENARIOS[scenario]
    chain = [
        {**stage, "depends_on": [] if i == 0 else [_LINEAR_STAGES[i - 1]["name"]]}
        for i, stage in enumerate(_LINEAR_STAGES)
    ]
    linear = _assembled(
        CascadeEvaluator(problem, stages=_LINEAR_STAGES),
        CascadeEvaluator._run_configured_stages, monkeypatch, overrides,
    )
    dag = _assembled(
        CascadeEvaluator(problem, stages=chain),
        CascadeEvaluator._run_configured_stages, monkeypatch, overrides,
    )
    schedule = dag.metadata.pop("stage_schedule")
    assert schedule["schema"] == STAGE_SCHEDULE_SCHEMA
    assert json.dumps(dag.to_dict()) == json.dumps(linear.to_dict())
    expected_pruned = 3 - len(linear.metadata["configured_stage_results"])
    assert schedule["upstream_pruned_count"] == expected_pruned
    assert schedule["speculative_pruned_count"] == 0


# --- difficulty levels follow the actual execution order ------------------------


def _leveled_dag(levels: dict[str, int]) -> list[dict]:
    """final(gate, side), gate(smoke), side(smoke), smoke() in that declaration order."""

    def stage(name: str, depends_on: list[str]) -> dict:
        return {
            "name": name,
            "depends_on": depends_on,
            "mode": "embedded_evaluate",
            "eval_inputs": {"case": name},
            "difficulty_or_scale": {
                "label": name, "level": levels[name], "rationale": "fixture",
            },
            "test_set": {"id": name, "source": "eval_inputs"},
        }

    return [
        stage("final", ["gate", "side"]),
        stage("gate", ["smoke"]),
        stage("side", ["smoke"]),
        stage("smoke", []),
    ]


def test_execution_order_of_the_level_fixture_is_smoke_gate_side_final():
    graph = StageGraph.from_stage_specs(_leveled_dag(
        {"final": 1, "gate": 2, "side": 3, "smoke": 4}
    ))
    assert graph.order == ("smoke", "gate", "side", "final")


def test_levels_increasing_in_declaration_but_not_execution_order_are_rejected(problem):
    stages = _leveled_dag({"final": 1, "gate": 2, "side": 3, "smoke": 4})
    with pytest.raises(StageGraphLevelOrderError, match="execution order") as info:
        _validate_eval_stages(stages)
    assert (info.value.previous, info.value.current) == ("smoke", "gate")
    with pytest.raises(ConfigError, match="execution order"):
        CascadeEvaluator(problem, stages=stages)


def test_levels_increasing_in_execution_order_are_accepted(problem):
    stages = _leveled_dag({"final": 4, "gate": 2, "side": 3, "smoke": 1})
    _validate_eval_stages(stages)
    CascadeEvaluator(problem, stages=stages)


def test_equal_levels_on_parallel_branches_are_rejected():
    stages = _leveled_dag({"final": 4, "gate": 2, "side": 2, "smoke": 1})
    with pytest.raises(ConfigError, match="strictly increasing"):
        _validate_eval_stages(stages)


def test_linear_level_rule_is_unchanged():
    stages = _leveled_dag({"final": 4, "gate": 3, "side": 2, "smoke": 1})
    for stage in stages:
        del stage["depends_on"]
    with pytest.raises(ConfigError, match="strictly increasing"):
        _validate_eval_stages(stages)
    stages.reverse()
    _validate_eval_stages(stages)


# --- evaluator work limits are soft (checked between evaluations) ---------------


def _launch_logging_problem(tmp_path: Path) -> tuple[Problem, Path]:
    problem_dir = tmp_path / "problem"
    problem_dir.mkdir()
    log = tmp_path / "launches.txt"
    (problem_dir / "validate.py").write_text(
        "def evaluate(code, workspace, stage):\n"
        f"    with open({str(log)!r}, 'a', encoding='utf-8') as handle:\n"
        "        handle.write(stage['name'] + '\\n')\n"
        "    return {'score': 0.5, 'is_valid': True}\n",
        encoding="utf-8",
    )
    return (
        Problem(
            name="limits",
            task_description="t",
            metrics=[{"name": "score", "primary": True, "bounds": [0.0, 1.0]}],
            primary_metric="score",
            primary_bounds=(0.0, 1.0),
            validate_path=problem_dir / "validate.py",
            initial_programs=["x=1\n"],
            problem_dir=problem_dir,
        ),
        log,
    )


@pytest.mark.parametrize("graph", ["linear", "dag"])
def test_evaluator_work_limits_stop_new_evaluations_but_do_not_cut_one_short(
    tmp_path, monkeypatch, graph
):
    import libreevolve.core.loop as loop_module

    def no_provider(*args, **kwargs):
        pytest.fail("the limit test must not build an LLM")

    monkeypatch.setattr(loop_module, "build_llm", no_provider)
    problem, log = _launch_logging_problem(tmp_path)
    stages = [{"name": name} for name in ("a", "b", "c", "d")]
    if graph == "dag":
        stages[0]["depends_on"] = []
        stages[1]["depends_on"] = ["a"]
        stages[2]["depends_on"] = ["a"]
        stages[3]["depends_on"] = ["b", "c"]
    config = Config(
        max_generations=0,
        mutation_mode="diff",
        log_dir=str(tmp_path / "runs"),
        problem_name="limits",
        eval_stages=stages,
        max_evaluator_subprocess_attempts=2,
        max_evaluator_stage_samples=2,
    )
    loop_module.evolve(problem, config)

    launches = log.read_text(encoding="utf-8").split()
    runtime = json.loads(
        (tmp_path / "runs" / "limits" / "manifest.json").read_text(encoding="utf-8")
    )["runtime"]
    # Soft contract: the seed evaluation started under the limit, so its whole
    # four-stage cascade ran. Every physical launch is recorded, and the limit
    # then stops the run before any further evaluation.
    assert launches == ["a", "b", "c", "d"]
    assert runtime["consumed"]["evaluator_subprocess_attempts"] == len(launches)
    assert runtime["consumed"]["evaluator_stage_samples"] == len(launches)
    assert runtime["stop_reason"] == "max_evaluator_subprocess_attempts"


def test_soft_limit_notice_names_every_configured_soft_limit():
    assert soft_evaluator_work_limit_notice(Config()) is None
    assert soft_evaluator_work_limit_notice(Config(max_evaluations=3)) is None
    one = soft_evaluator_work_limit_notice(Config(max_evaluator_stage_samples=2))
    assert one is not None and "max_evaluator_stage_samples is a soft limit" in one
    both = soft_evaluator_work_limit_notice(
        Config(max_evaluator_subprocess_attempts=2, max_evaluator_stage_samples=2)
    )
    assert both is not None and "are soft limits" in both
    assert "not before each subprocess" in both


def test_soft_limit_list_covers_every_evaluator_run_limit():
    evaluator_limits = {
        field.name for field in dataclasses.fields(Config)
        if field.name.startswith("max_evaluator_")
    }
    assert set(SOFT_EVALUATOR_WORK_LIMITS) == evaluator_limits


@pytest.mark.parametrize("graph", ["linear", "dag"])
def test_resource_budget_max_attempts_is_a_hard_pre_spawn_cap(tmp_path, graph):
    problem, log = _launch_logging_problem(tmp_path)
    stages = [{"name": name} for name in ("a", "b", "c", "d")]
    if graph == "dag":
        stages[0]["depends_on"] = []
        stages[1]["depends_on"] = ["a"]
        stages[2]["depends_on"] = ["a"]
        stages[3]["depends_on"] = ["b", "c"]
    budget = EvaluatorResourceBudget(EvaluatorResourceCaps(max_attempts=2))
    result = CascadeEvaluator(problem, stages=stages, resource_budget=budget).evaluate(
        "x = 1\n", None
    )
    assert log.read_text(encoding="utf-8").split() == ["a", "b"]
    assert result.error == "resource_budget_exhausted"
    assert result.metadata["cascade_exit"]["category"] == "budget_exhausted"
    assert result.metadata["cascade_exit"]["stage"] == "c"
    assert ev.evaluation_accounting(result)["subprocess_attempts"] == 2
