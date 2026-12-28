"""Offline checks for the online knapsack simulator and exact oracle."""
from itertools import combinations

import pytest

from libreevolve.problems.benchmarks.online_knapsack import (
    MAX_CAPACITY,
    MAX_ITEMS,
    MAX_STREAMS,
    evaluate_streams,
    offline_optimum,
    simulate,
)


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
