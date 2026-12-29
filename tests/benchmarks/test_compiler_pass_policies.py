"""Policy evaluation contract for the compiler pass ordering microbenchmark."""
from __future__ import annotations

import importlib.util
from pathlib import Path
import sys

import pytest
import yaml

PROBLEM = (Path(__file__).resolve().parents[2]
           / "libreevolve/problems/benchmarks/compiler_passes")
SEED = (PROBLEM / "initial_programs/seed.py").read_text(encoding="utf-8")


def _load_validator():
    name = "compiler_pass_policy_validate_under_test"
    spec = importlib.util.spec_from_file_location(name, PROBLEM / "validate.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


policy = _load_validator()


def _policy(*names: str) -> str:
    return "def choose_passes():\n    return " + repr(tuple(names)) + "\n"


def test_seed_evaluates_and_costs_are_validator_owned():
    result = policy.evaluate(SEED)
    assert result["is_valid"] is True
    assert result["simulated_cycle_savings"] > 0
    assert result["code_size_reduction"] > 0
    assert result["training_cases"] == len(policy.training_cases())
    assert result == policy.evaluate(SEED)


def test_effective_ordering_beats_noop_and_reporting_is_separate():
    effective = policy.evaluate(_policy("constant_folding", "common_subexpression_elimination",
                                        "dead_code_elimination", "invariant_motion"))
    noop = policy.evaluate(_policy())
    report = policy.evaluate_holdout(_policy("constant_folding", "common_subexpression_elimination",
                                              "dead_code_elimination", "invariant_motion"))
    assert effective["is_valid"] and noop["is_valid"] and report["is_valid"]
    assert effective["simulated_cycle_savings"] > noop["simulated_cycle_savings"]
    assert effective["code_size_reduction"] > noop["code_size_reduction"]
    assert report["holdout_cases"] == len(policy.holdout_cases())
    training_graphs = {graph for graph, _ in policy.training_cases()}
    holdout_graphs = {graph for graph, _ in policy.holdout_cases()}
    assert not training_graphs.intersection(holdout_graphs)


@pytest.mark.parametrize("code", [
    _policy("unknown"),
    _policy(*(["dead_code_elimination"] * (policy.MAX_PASSES + 1))),
    "def choose_passes():\n    return ['dead_code_elimination']\n",
    "def choose_passes():\n    return None\n",
    "def other():\n    return ()\n",
])
def test_unknown_malformed_or_overlong_policies_are_rejected(code):
    result = policy.evaluate(code)
    assert result["is_valid"] is False
    assert result["simulated_cycle_savings"] == 0
    assert result["code_size_reduction"] == 0


def test_faulty_supported_transform_is_rejected_by_equivalence_check(monkeypatch):
    from libreevolve.problems.benchmarks.compiler_passes.ir_sim import Graph

    def faulty(graph: Graph) -> Graph:
        return Graph(graph.inputs, graph.index, graph.iterations, graph.preheader,
                     graph.body, (graph.inputs[0],))

    monkeypatch.setitem(policy.PASSES, "dead_code_elimination", faulty)
    result = policy.evaluate(_policy("dead_code_elimination"))
    assert result["is_valid"] is False
    assert result["simulated_cycle_savings"] == 0
    assert result["code_size_reduction"] == 0


def test_metrics_match_results_and_docs_state_simulator_limits():
    declared = yaml.safe_load((PROBLEM / "metrics.yaml").read_text(encoding="utf-8"))
    names = {item["name"] for item in declared["metrics"]}
    assert names | {"is_valid", "training_cases"} == set(policy.evaluate(SEED))
    assert names | {"is_valid", "holdout_cases"} == set(policy.evaluate_holdout(SEED))
    readme = (PROBLEM / "README.md").read_text(encoding="utf-8").lower()
    assert "simulated" in readme and "hardware" in readme
