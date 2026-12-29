"""Offline checks for the online knapsack simulator and exact oracle."""
from itertools import combinations
from pathlib import Path

import pytest

from libreevolve.cli_benchmarks import problem_source, scaffold_problem
from libreevolve.core import evaluator as engine_evaluator
from libreevolve.core.evaluator import CascadeEvaluator
from libreevolve.problems.benchmarks.online_knapsack import (
    MAX_CAPACITY,
    MAX_ITEMS,
    MAX_STREAMS,
    evaluate_streams,
    offline_optimum,
    simulate,
)
from libreevolve.problems.examples.online_knapsack_adversarial import validate
from libreevolve.problems.examples.online_knapsack_adversarial.held_out import validate_holdout
from libreevolve.problems.loader import load_problem

PROBLEM = "online_knapsack_adversarial"
GREEDY = "def decide_accept(weight, value, remaining, capacity, step): return weight <= remaining"


def brute_force(items, capacity):
    return max(
        (sum(v for _, v in subset)
         for size in range(len(items) + 1)
         for subset in combinations(items, size)
         if sum(w for w, _ in subset) <= capacity),
        default=0,
    )


def test_optimum_matches_brute_force_and_never_reuses_an_item():
    fixtures = [[], [(2, 3)], [(1, 2), (2, 4), (3, 5)],
                [(2, 7), (2, 7), (5, 20)], [(4, 0), (8, 10)]]
    for items in fixtures:
        for capacity in range(9):
            assert offline_optimum(items, capacity) == brute_force(items, capacity)
    assert offline_optimum([(2, 3)], 6) == 3


def test_simulator_sees_only_current_item_and_remaining_capacity():
    seen = []
    def decide(*args):
        seen.append(args)
        return len(seen) == 1
    assert simulate([(2, 5), (3, 9)], 4, decide) == 5
    assert seen == [(2, 5, 4, 4, 0), (3, 9, 2, 4, 1)]


def test_invalid_decisions_and_infeasible_acceptance_stop_immediately():
    calls = []
    def invalid(*args):
        calls.append(args)
        return 1
    with pytest.raises(TypeError):
        simulate([(1, 1), (1, 2)], 1, invalid)
    assert len(calls) == 1
    with pytest.raises(ValueError, match="capacity"):
        simulate([(2, 1)], 1, lambda *args: True)
    assert simulate([(2, 1)], 1, lambda *args: False) == 0


@pytest.mark.parametrize("items,capacity", [
    ([], -1), ([], True), ([], MAX_CAPACITY + 1),
    ([(0, 1)], 1), ([(-1, 1)], 1), ([(1, -1)], 1),
    ([(True, 1)], 1), ([(1, 1.5)], 1), ([(1,)], 1),
    ([(1, 1)] * (MAX_ITEMS + 1), 1),
])
def test_invalid_inputs_fail_before_policy_is_called(items, capacity):
    calls = []
    with pytest.raises((TypeError, ValueError)):
        simulate(items, capacity, lambda *args: calls.append(args))
    assert calls == []
    with pytest.raises((TypeError, ValueError)):
        offline_optimum(items, capacity)


def test_ratios_zero_optimum_and_empty_suite():
    result = evaluate_streams([[], [(1, 4)], [(3, 9)]], 2,
                              lambda *args: False)
    assert result.ratios == (1.0, 0.0, 1.0)
    assert result.worst_ratio == 0.0
    assert result.mean_ratio == pytest.approx(2 / 3)
    with pytest.raises(ValueError):
        evaluate_streams([], 2, lambda *args: False)
    with pytest.raises(ValueError):
        evaluate_streams([[]] * (MAX_STREAMS + 1), 2, lambda *args: False)


def test_invalid_later_stream_does_not_call_policy():
    calls = []
    with pytest.raises(ValueError):
        evaluate_streams([[(1, 1)], [(0, 1)]], 2,
                         lambda *args: calls.append(args))
    assert calls == []


def test_reservation_improves_on_greedy_for_increasing_density_traps():
    streams = [[(1, 1)] * 4 + [(1, 4)] * 4,
               [(1, 1)] * 4 + [(1, 8)] * 4]
    def greedy(weight, value, remaining, total, step):
        return weight <= remaining
    def reserve(weight, value, remaining, total, step):
        return weight <= remaining and (step >= total or remaining > total // 2)
    greedy_result = evaluate_streams(streams, 4, greedy)
    reserve_result = evaluate_streams(streams, 4, reserve)
    assert greedy_result.ratios == (0.25, 0.125)
    assert reserve_result.ratios == (0.625, 0.5625)
    assert reserve_result.worst_ratio > greedy_result.worst_ratio
    assert reserve_result.mean_ratio > greedy_result.mean_ratio


def test_bundled_seed_improves_both_training_ratios() -> None:
    prefix, ramp, _ = validate.training_streams()
    assert ramp[:len(prefix)] == prefix
    seed_code, = load_problem(problem_source(PROBLEM)).initial_programs
    assert "EVOLVE-BLOCK-START" in seed_code
    greedy = validate.evaluate(GREEDY)
    seed = validate.evaluate(seed_code)
    assert greedy == {
        "is_valid": True,
        "worst_ratio": 1 / 16,
        "mean_ratio": pytest.approx((1 + 1 / 16 + 4 / 43) / 3),
    }
    assert seed == validate.evaluate(seed_code)
    assert seed["is_valid"]
    assert seed["worst_ratio"] == 11 / 32 > greedy["worst_ratio"]
    assert seed["mean_ratio"] > greedy["mean_ratio"]


def test_candidate_state_restarts_at_each_stream() -> None:
    stateful = """
next_step = 0
def decide_accept(weight, value, remaining, capacity, step):
    global next_step
    assert step == next_step
    next_step += 1
    return weight <= remaining
"""
    assert validate.evaluate(stateful) == validate.evaluate(GREEDY)
    assert validate_holdout.evaluate_holdout(stateful) == validate_holdout.evaluate_holdout(GREEDY)


@pytest.mark.parametrize("invalid", [
    "def decide_accept(*args): return True",  # accepts an item after capacity is exhausted
    "def decide_accept(*args): return 1",  # truthy non-Bool
    "def decide_accept(*args): raise SystemExit()",
    "decide_accept = 0",
    "def decide_accept(",
])
def test_both_splits_reject_infeasible_or_broken_policies(invalid: str) -> None:
    expected = {"is_valid": False, "worst_ratio": 0.0, "mean_ratio": 0.0}
    assert validate.evaluate(invalid) == expected
    assert validate_holdout.evaluate_holdout(invalid) == expected


def test_holdout_is_disjoint_and_training_does_not_use_it(monkeypatch: pytest.MonkeyPatch) -> None:
    assert set(validate.training_streams()).isdisjoint(validate_holdout.held_out_streams())
    assert validate_holdout.evaluate_holdout(GREEDY)["worst_ratio"] == 1 / 10
    assert validate.evaluate(GREEDY)["worst_ratio"] == 1 / 16

    def unexpected_holdout() -> validate.Streams:
        pytest.fail("training must not request the reporting streams")

    monkeypatch.setattr(validate_holdout, "held_out_streams", unexpected_holdout)
    assert validate.evaluate(GREEDY)["is_valid"]


def test_scaffold_excludes_holdout_and_scores_seed_from_checkout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Tests also run from an uninstalled checkout. Point the real validator
    # subprocesses at this tree without changing the production environment policy.
    checkout = Path(__file__).resolve().parents[2]
    validator_env = engine_evaluator._validator_env
    monkeypatch.setattr(engine_evaluator, "_validator_env", lambda allow: {
        **validator_env(allow), "PYTHONPATH": str(checkout),
    })
    source = problem_source(PROBLEM)
    assert load_problem(source).held_out is not None
    scaffold = tmp_path / PROBLEM
    assert scaffold_problem(PROBLEM, scaffold).seed_count == 1
    assert not (scaffold / "held_out").exists()
    problem = load_problem(scaffold)
    assert problem.held_out is None
    seed_code, = problem.initial_programs
    metrics = validate.evaluate(seed_code)
    result = CascadeEvaluator(problem, timeout_sec=15).evaluate(seed_code, None)
    assert result.is_valid, (result.error, result.stderr)
    assert result.metrics == metrics
    assert result.fitness == metrics["worst_ratio"]
