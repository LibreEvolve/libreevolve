"""Offline checks for the synthetic two-resource scheduling simulator.

Workloads are seeded synthetic traces, never real cluster data. Heuristic
comparisons below calibrate that the score separates placement policies;
they are not evidence of any published scheduling result.
"""
from __future__ import annotations

from fractions import Fraction
import importlib.util
from pathlib import Path
import random
import sys

import pytest
import yaml

from libreevolve.core.evaluator import CascadeEvaluator, preflight_evaluator_contracts
from libreevolve.problems.loader import load_problem

EXAMPLE = (Path(__file__).resolve().parents[2]
           / "libreevolve/problems/examples/scheduling_vector_bp")
SEED_CODE = (EXAMPLE / "initial_programs/seed.py").read_text(encoding="utf-8")


def _load_validator():
    name = "scheduling_vector_bp_validate_under_test"
    spec = importlib.util.spec_from_file_location(name, EXAMPLE / "validate.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


sim = _load_validator()
Task, Case = sim.Task, sim.Case

BALANCED = '''def choose_machine(demand, free, capacity):
    cpu, mem = demand
    best = None
    for i, (fc, fm) in enumerate(free):
        if cpu <= fc and mem <= fm:
            a = (fc - cpu) / capacity[i][0]
            b = (fm - mem) / capacity[i][1]
            key = abs(a - b) + 0.5 * (a + b)
            if best is None or key < best[0]:
                best = (key, i)
    return best[1]
'''
INVALID = {"quality": 0.0, "stranded_cpu_fraction": 0.0,
           "stranded_mem_fraction": 0.0, "unplaced_fraction": 0.0,
           "placed_tasks": 0, "case_count": 0, "is_valid": False}


def _first_fit(demand, free, capacity):
    return next(i for i, (c, m) in enumerate(free) if demand[0] <= c and demand[1] <= m)


# ---------------------------------------------------------- workloads


def test_training_and_holdout_traces_are_deterministic_and_leave_global_rng_alone():
    random.seed(1234)
    before = random.getstate()
    assert sim.training_cases() == sim.training_cases()
    assert sim.holdout_cases() == sim.holdout_cases()
    assert random.getstate() == before
    assert sim.generate_case(5, ((16, 64),) * 3, 40) == sim.generate_case(5, ((16, 64),) * 3, 40)
    assert sim.generate_case(5, ((16, 64),) * 3, 40) != sim.generate_case(6, ((16, 64),) * 3, 40)


def test_synthetic_cases_are_well_formed_and_splits_are_disjoint():
    training, holdout = sim.training_cases(), sim.holdout_cases()
    for case in (*training, *holdout):
        sim.check_case(case)
    for case in (*training[3:], *holdout):
        assert case.probe == sim.probe_shape(case.tasks)
        assert len(case.tasks) > 200
    assert not {c.tasks for c in training} & {c.tasks for c in holdout}
    assert not {c.machines for c in training} & {c.machines for c in holdout}


def test_probe_shape_is_componentwise_lower_median():
    tasks = (Task(0, 1, 5, 1), Task(0, 1, 1, 9), Task(0, 1, 3, 4), Task(0, 1, 9, 2))
    assert sim.probe_shape(tasks) == (3, 2)
    assert sim.probe_shape(()) == (1, 1)


@pytest.mark.parametrize("case, fragment", [
    (Case((), (), (1, 1)), "at least one machine"),
    (Case(((0, 4),), (), (1, 1)), "positive ints"),
    (Case(((4, 4),), (), (5, 1)), "probe must fit"),
    (Case(((4, 4),), (Task(0, 1, 5, 1),), (1, 1)), "fit at least one"),
    (Case(((4, 4),), (Task(0, 0, 1, 1),), (1, 1)), "positive"),
    (Case(((4, 4),), (Task(0, 1, 1.0, 1),), (1, 1)), "ints"),
    (Case(((4, 4),), (Task(2, 1, 1, 1), Task(1, 1, 1, 1)), (1, 1)), "sorted"),
])
def test_malformed_cases_fail_closed_before_candidate_runs(case, fragment):
    calls = []
    with pytest.raises(ValueError, match=fragment):
        sim.simulate(lambda *args: calls.append(args) or 0, case)
    assert calls == []


# ---------------------------------------------------------- exact simulation


HAND_CASE = Case(((10, 10),), (
    Task(0, 5, 9, 1),   # leaves (1, 9): CPU below probe, so all 10 free units strand
    Task(1, 5, 9, 9),   # fits nowhere: unplaced, candidate not consulted
    Task(5, 1, 9, 9),   # first task departs at 5 before this arrival; leaves (1, 1)
), (2, 2))


def test_hand_computed_trace_scores_stranded_capacity_exactly():
    calls = []

    def chooser(demand, free, capacity):
        calls.append((demand, free, capacity))
        return 0

    result = sim.simulate(chooser, HAND_CASE)
    assert result == sim.SimResult(placed=2, unplaced=1, stranded_cpu=3, stranded_mem=19,
                                   capacity_cpu=30, capacity_mem=30, snapshots=3, error=None)
    assert calls == [((9, 1), [(10, 10)], [(10, 10)]), ((9, 9), [(10, 10)], [(10, 10)])]
    exact = sim.score([result])
    assert exact["stranded_cpu_fraction"] == Fraction(1, 10)
    assert exact["stranded_mem_fraction"] == Fraction(19, 30)
    assert exact["unplaced_fraction"] == Fraction(1, 3)
    assert exact["quality"] == Fraction(19, 45)


def test_placement_choice_changes_stranding_on_two_machines():
    case = Case(((8, 8), (8, 8)), (Task(0, 9, 6, 2), Task(0, 9, 2, 6)), (3, 3))
    packed = sim.simulate(_first_fit, case)
    script = iter((0, 1))
    split = sim.simulate(lambda *args: next(script), case)
    assert packed.error is None and split.error is None
    # Snapshot 1 (both): m0 free (2,6) strands (2,6).
    # Pairing: snapshot 2 m0 free (0,0) strands nothing more.
    assert (packed.stranded_cpu, packed.stranded_mem) == (2, 6)
    # Splitting: snapshot 2 m0 (2,6) and m1 (6,2) both miss the (3,3) probe.
    assert (split.stranded_cpu, split.stranded_mem) == (10, 14)
    assert sim.score([packed])["quality"] > sim.score([split])["quality"]


def test_departures_at_arrival_time_are_released_first():
    case = Case(((4, 4),), (Task(0, 3, 4, 4), Task(3, 1, 4, 4)), (1, 1))
    result = sim.simulate(lambda *args: 0, case)
    assert (result.placed, result.unplaced) == (2, 0)
    late = Case(((4, 4),), (Task(0, 4, 4, 4), Task(3, 1, 4, 4)), (1, 1))
    assert sim.simulate(lambda *args: 0, late).unplaced == 1


def test_candidate_mutation_of_views_cannot_change_simulator_state():
    def vandal(demand, free, capacity):
        free.clear()
        capacity.clear()
        return 0

    assert sim.simulate(vandal, HAND_CASE) == sim.simulate(lambda *a: 0, HAND_CASE)


# ---------------------------------------------------------- infeasible placements


@pytest.mark.parametrize("choice, fragment", [
    (1, "out of range"),
    (-1, "out of range"),
    (True, "must be int"),
    (0.0, "must be int"),
    (None, "must be int"),
    ("0", "must be int"),
])
def test_simulate_rejects_infeasible_or_malformed_indices(choice, fragment):
    result = sim.simulate(lambda *args: choice, HAND_CASE)
    assert result.error is not None and fragment in result.error
    assert result.placed == 0 and result.snapshots == 0


def test_simulate_rejects_machine_without_room():
    case = Case(((4, 4), (4, 4)), (Task(0, 9, 3, 3), Task(0, 9, 3, 3)), (1, 1))
    result = sim.simulate(lambda *args: 0, case)
    assert result.error == "task 1: machine 0 lacks room"


@pytest.mark.parametrize("code", [
    "def choose_machine(demand, free, capacity):\n    return len(free)\n",
    "def choose_machine(demand, free, capacity):\n    return 0\n",  # overcommits
    "def choose_machine(demand, free, capacity):\n    return True\n",
    "def choose_machine(demand, free, capacity):\n    raise RuntimeError('boom')\n",
    "def choose_machine(demand, free, capacity):\n    raise SystemExit(0)\n",
    "def place(demand, free, capacity):\n    return 0\n",
    "choose_machine = 3\n",
    "def choose_machine(:\n",
])
def test_infeasible_candidates_invalidate_the_whole_evaluation(code):
    assert sim.evaluate(code) == INVALID
    assert sim.evaluate_holdout(code) == INVALID


# ---------------------------------------------------------- evaluation contract


@pytest.mark.parametrize("evaluate, cases", [
    (sim.evaluate, sim.training_cases),
    (sim.evaluate_holdout, sim.holdout_cases),
])
def test_seed_is_valid_and_metrics_match_exact_scores(evaluate, cases):
    result = evaluate(SEED_CODE)
    exact = sim.score([sim.simulate(_first_fit, case) for case in cases()])
    assert result == {
        "quality": float(exact["quality"]),
        "stranded_cpu_fraction": float(exact["stranded_cpu_fraction"]),
        "stranded_mem_fraction": float(exact["stranded_mem_fraction"]),
        "unplaced_fraction": float(exact["unplaced_fraction"]),
        "placed_tasks": exact["placed_tasks"],
        "case_count": len(cases()),
        "is_valid": True,
    }
    assert 0 < result["quality"] < 1
    assert result["unplaced_fraction"] > 0, "corpus should pressure the fleet"
    assert result == evaluate(SEED_CODE)


@pytest.mark.parametrize("evaluate", [sim.evaluate, sim.evaluate_holdout])
def test_balance_aware_heuristic_scores_above_first_fit_seed(evaluate):
    seed, balanced = evaluate(SEED_CODE), evaluate(BALANCED)
    assert seed["is_valid"] and balanced["is_valid"]
    assert seed["quality"] < balanced["quality"] < 1
    assert balanced["stranded_mem_fraction"] < seed["stranded_mem_fraction"]


def test_metrics_yaml_declares_exactly_the_evaluated_metrics():
    declared = yaml.safe_load((EXAMPLE / "metrics.yaml").read_text(encoding="utf-8"))
    names = [metric["name"] for metric in declared["metrics"]]
    assert set(names) | {"is_valid"} == set(sim.evaluate(SEED_CODE))
    assert set(names) | {"is_valid"} == set(INVALID)
    assert [m["name"] for m in declared["metrics"] if m.get("primary")] == ["quality"]


def test_bundled_problem_loads_and_seed_passes_subprocess_evaluator_contract():
    problem = load_problem(EXAMPLE)
    assert problem.name == "scheduling_vector_bp"
    assert problem.primary_metric == "quality"
    preflight_evaluator_contracts(problem)
    result = CascadeEvaluator(problem).evaluate(SEED_CODE, None)
    assert result.is_valid is True, result.metadata.get("malformed_metrics")
    assert result.metrics["quality"] == pytest.approx(sim.evaluate(SEED_CODE)["quality"])
