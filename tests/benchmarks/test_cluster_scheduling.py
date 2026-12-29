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
    first = validate.evaluate(SEED)
    latency[0] = 999.0
    second = validate.evaluate(SEED)
    assert first["quality"] == second["quality"]
    assert first["stranded_capacity_pct"] == second["stranded_capacity_pct"]
    assert first["failed_placements"] == second["failed_placements"]
    assert first["p95_scheduling_latency_us"] != second["p95_scheduling_latency_us"]


def test_metrics_match_validator_outputs():
    declared = yaml.safe_load((PROBLEM / "metrics.yaml").read_text(encoding="utf-8"))
    assert {metric["name"] for metric in declared["metrics"]} | {"is_valid"} == set(validate.evaluate(SEED))
    assert [metric["name"] for metric in declared["metrics"] if metric.get("primary")] == ["quality"]
