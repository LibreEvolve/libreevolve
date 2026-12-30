"""Offline contract tests for the cluster scheduling benchmark."""
from dataclasses import replace
from pathlib import Path

import yaml

from libreevolve.problems.benchmarks.cluster_scheduling import validate
from libreevolve.problems.loader import load_problem

PROBLEM = Path(__file__).resolve().parents[2] / "libreevolve/problems/benchmarks/cluster_scheduling"
SEED = (PROBLEM / "initial_programs/seed.py").read_text(encoding="utf-8")


def test_problem_loads_and_seed_is_valid():
    problem = load_problem(PROBLEM)
    assert problem.name == "cluster_scheduling"
    assert problem.primary_metric == "quality"
    assert problem.initial_programs == [SEED]
    result = validate.evaluate(SEED)
    assert result["is_valid"]
    assert 0 <= result["quality"] <= 1
    assert result["failed_placements"] >= 0
    assert 0 <= result["stranded_capacity_pct"] <= 100


def test_poor_policy_cannot_refuse_and_scores_below_seed():
    poor = "def score(task, placement): return int('gpu' in placement.machine.labels)"
    seed_result = validate.evaluate(SEED)
    poor_result = validate.evaluate(poor)
    assert seed_result["is_valid"] and poor_result["is_valid"]
    assert poor_result["quality"] < seed_result["quality"]
    assert poor_result["failed_placements"] > 0


def test_bad_callback_output_invalidates_without_metric_claims():
    for source in (
        "def score(task, placement): return float('nan')",
        "def score(task, placement): return True",
        "def score(task, placement): return object()",
        "def score(task, placement): raise RuntimeError('bad policy')",
        "x = 1",
    ):
        result = validate.evaluate(source)
        assert result["is_valid"] is False


def test_evaluation_trace_set_is_not_used_for_search(monkeypatch):
    seen = []
    original = validate._cases

    def record(seeds):
        seen.append(seeds)
        return original(seeds)

    monkeypatch.setattr(validate, "_cases", record)
    validate.evaluate(SEED)
    assert seen == [validate.TRAIN_SEEDS]
    validate.evaluate_evaluation(SEED)
    assert seen == [validate.TRAIN_SEEDS, validate.EVALUATION_SEEDS]
    assert set(validate.TRAIN_SEEDS).isdisjoint(validate.EVALUATION_SEEDS)


def test_fitness_is_repeatable_and_does_not_depend_on_latency(monkeypatch):
    original = validate.simulator.simulate
    latency = [1.0]

    def timed(case, policy):
        return replace(original(case, policy), p95_scheduling_latency_us=latency[0])

    monkeypatch.setattr(validate.simulator, "simulate", timed)
    first = validate.evaluate_diagnostics(SEED)
    latency[0] = 999.0
    second = validate.evaluate_diagnostics(SEED)
    assert first["quality"] == second["quality"]
    assert first["stranded_capacity_pct"] == second["stranded_capacity_pct"]
    assert first["failed_placements"] == second["failed_placements"]
    assert first["p95_scheduling_latency_us"] != second["p95_scheduling_latency_us"]


def test_timing_does_not_change_selection_or_archive_retention(monkeypatch):
    from libreevolve.core.database import _metric_order_from_objective_schema
    from libreevolve.core.evaluator import _validate_metrics
    from libreevolve.core.loop import _annotate_metric_policy
    from libreevolve.population.map_elites import MAPElites
    from libreevolve.population.program import Program

    problem = load_problem(PROBLEM)
    original = validate.simulator.simulate
    latency = [999999999.0]

    def timed(case, policy):
        return replace(original(case, policy), p95_scheduling_latency_us=latency[0])

    monkeypatch.setattr(validate.simulator, "simulate", timed)
    slow_diagnostic = validate.evaluate_diagnostics(SEED)
    slow = _validate_metrics(validate.evaluate(SEED), problem)
    latency[0] = 1.0
    fast_diagnostic = validate.evaluate_diagnostics(SEED)
    fast = _validate_metrics(validate.evaluate(SEED), problem)
    assert slow_diagnostic["p95_scheduling_latency_us"] != fast_diagnostic["p95_scheduling_latency_us"]
    assert slow == fast
    order = _metric_order_from_objective_schema(problem.objective_schema())
    assert "p95_scheduling_latency_us" not in order
    programs = [Program(id=name, code=SEED, fitness=result["quality"],
                        metrics=result, evaluation={"is_valid": True})
                for name, result in (("slow", slow), ("fast", fast))]
    for program in programs:
        _annotate_metric_policy(program, problem)
        assert "p95_scheduling_latency_us" not in program.metadata["normalized_metrics"]
    assert programs[0].metadata["selection_score"] == programs[1].metadata["selection_score"]
    for policy in ("scalar", "lexicographic", "pareto_front"):
        archive = MAPElites(bins=1, metric_order=order, archive_replacement_policy=policy)
        assert archive.add(programs[0])["entered_cell"]
        assert not archive.add(programs[1])["cell_replaced"]
        assert archive.cell_front((0, 0, 0))[0].id == "slow"


def test_metrics_match_validator_outputs():
    declared = yaml.safe_load((PROBLEM / "metrics.yaml").read_text(encoding="utf-8"))
    assert {metric["name"] for metric in declared["metrics"]} | {"is_valid"} == set(validate.evaluate(SEED))
    assert [metric["name"] for metric in declared["metrics"] if metric.get("primary")] == ["quality"]
    assert "p95_scheduling_latency_us" in validate.evaluate_evaluation(SEED)
    assert set(validate.evaluate("x = 1")) == {metric["name"] for metric in declared["metrics"]} | {"is_valid"}


def test_documented_workspace_and_affinity():
    from libreevolve.problems.abstractions import problem_seed_workspace

    workspace = problem_seed_workspace(load_problem(PROBLEM), 0)
    prompt = (PROBLEM / "task_description.txt").read_text(encoding="utf-8")
    readme = (PROBLEM / "README.md").read_text(encoding="utf-8")
    assert workspace.primary_file == "seed.py"
    assert set(workspace.files) == {"seed.py"}
    assert "in seed.py." in prompt
    assert "initial_programs/seed.py" in readme
    for text in (prompt, readme):
        assert "No generated training or evaluation task has an affinity requirement" in text or \
            "no generated training or evaluation task has an affinity requirement" in text
    for seeds in (validate.TRAIN_SEEDS, validate.EVALUATION_SEEDS):
        assert all(not task.affinity for case in validate._cases(seeds) for task in case.tasks)


def test_documented_worst_trace_latency_includes_infeasible_arrivals(monkeypatch):
    simulator = validate.simulator
    machine = simulator.Machine("m", (1, 1, 0))
    tasks = tuple(simulator.Task(str(i), i, 1, (2, 1, 0)) for i in range(180))
    cases = tuple(simulator.Case((machine,), tasks, (1, 1, 0)) for _ in range(3))
    durations = [[1000] * 170 + [100000] * 10, [1000] * 180, [1000] * 180]
    original = simulator.simulate
    calls = iter(durations)

    def simulated(case, policy):
        ticks = iter(tick for duration in next(calls) for tick in (0, duration))
        return original(case, policy, clock=lambda: next(ticks))

    monkeypatch.setattr(simulator, "simulate", simulated)
    result = validate._evaluate("def score(task, placement): raise AssertionError()", cases)
    assert result["is_valid"]
    assert result["failed_placements"] == 540
    assert result["p95_scheduling_latency_us"] == 100.0
    for name in ("README.md", "task_description.txt"):
        text = (PROBLEM / name).read_text(encoding="utf-8")
        assert "worst per-trace p95 scheduling latency" in text
        assert "nearest-rank p95" in text
        assert "including arrivals with no feasible machine or callbacks" in text


def test_roadmap_links_available_cluster_benchmark():
    roadmap = (PROBLEM.parents[3] / "docs/roadmap.md").read_text(encoding="utf-8")
    section = roadmap.split("### 7. Math & Systems Benchmarks", 1)[1].split("### 8.", 1)[0]
    assert "Available today: the loadable source-tree [cluster scheduling benchmark]" in section
    assert "synthetic training traces" in section
    assert "`evaluate_evaluation(code)`" in section
    assert (PROBLEM.parents[3] / "docs" / "../libreevolve/problems/benchmarks/cluster_scheduling/README.md").is_file()


def test_roadmap_keeps_cluster_and_nikodym_entries():
    roadmap = (PROBLEM.parents[3] / "docs/roadmap.md").read_text(encoding="utf-8")
    section = roadmap.split("### 7. Math & Systems Benchmarks", 1)[1].split("### 8.", 1)[0]
    assert "[cluster scheduling benchmark]" in section
    assert "`verify_nikodym`" in section
    assert "punctured line" in section
    assert "<<<<<<<" not in roadmap and ">>>>>>>" not in roadmap
