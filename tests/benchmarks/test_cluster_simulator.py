"""Offline tests for the cluster placement engine."""
from dataclasses import FrozenInstanceError
from fractions import Fraction
import random

import pytest

from libreevolve.problems.benchmarks.cluster_scheduling.simulator import (
    Case, Machine, Task, generate_case, simulate,
)


def clock(values):
    ticks = iter(values)
    return lambda: next(ticks)


def test_hand_trace_and_resource_reuse():
    case = Case((Machine("a", (10, 10, 2), frozenset({"east"})),), (
        Task("first", 0, 5, (9, 1, 1), frozenset({"east"})),
        Task("failed", 1, 2, (9, 9, 1)),
        Task("reuse", 5, 1, (9, 9, 2)),
    ), (2, 2, 1))
    result = simulate(case, lambda task, placement: 0, clock=clock([0, 1000, 1000, 3000, 3000, 6000]))
    assert result.placements == (("first", "a"), ("reuse", "a"))
    assert result.failed_placements == 1
    # Three snapshots: stranded totals 11 + 11 + 2 of 22 capacity units.
    assert result.stranded_capacity_pct == Fraction(400, 11)
    assert result.p95_scheduling_latency_us == 3


def test_departures_priority_and_stable_ties():
    case = Case((Machine("b", (1, 1, 0)), Machine("a", (1, 1, 0))), (
        Task("old", 0, 1, (1, 1, 0)),
        Task("low", 1, 3, (1, 1, 0), priority=0),
        Task("high-first", 1, 3, (1, 1, 0), priority=2),
        Task("high-second", 1, 3, (1, 1, 0), priority=2),
    ), (1, 1, 0))
    result = simulate(case, lambda task, placement: 1, clock=clock(range(8)))
    assert result.placements == (("old", "a"), ("high-first", "a"), ("high-second", "b"))
    assert result.failed_placements == 1


def test_affinity_capacity_and_immutable_views():
    case = Case((Machine("a", (4, 4, 0), frozenset({"west"})),
                 Machine("b", (4, 4, 1), frozenset({"east"}))), (
        Task("impossible", 0, 1, (1, 1, 0), frozenset({"north"})),
        Task("gpu", 0, 1, (1, 1, 1), frozenset({"east"})),
    ), (1, 1, 0))
    seen = []
    def score(task, placement):
        seen.append(placement.machine.id)
        with pytest.raises((FrozenInstanceError, AttributeError, TypeError)):
            placement.free = (100, 100, 100)
        return 0
    result = simulate(case, score, clock=clock(range(4)))
    assert result.failed_placements == 1
    assert result.placements == (("gpu", "b"),)
    assert seen == ["b"]


class IntScore(int):
    def __int__(self):
        raise AssertionError("integer score conversion was overridden")

    def __float__(self):
        raise AssertionError("integer score was converted to float")

    def __gt__(self, other):
        raise AssertionError("integer score comparison was overridden")


class FloatScore(float):
    def __float__(self):
        raise AssertionError("float score conversion was overridden")

    def __gt__(self, other):
        raise AssertionError("float score comparison was overridden")


@pytest.mark.parametrize("score", [
    float("nan"), float("inf"), -float("inf"), True, None, "1",
    pytest.param(FloatScore("nan"), id="nonfinite-float-subclass"),
])
def test_invalid_scores_are_rejected(score):
    case = Case((Machine("a", (1, 1, 0)),), (Task("t", 0, 1, (1, 1, 0)),), (1, 1, 0))
    with pytest.raises(ValueError, match="score"):
        simulate(case, lambda *args: score, clock=clock([0, 1]))


def test_seeded_generation_and_timing_independence():
    fleet = (Machine("a", (8, 8, 2)), Machine("b", (8, 8, 2)))
    before = random.getstate()
    case = generate_case(41, fleet, 30)
    assert case == generate_case(41, fleet, 30)
    assert case != generate_case(42, fleet, 30)
    assert random.getstate() == before
    a = simulate(case, lambda *args: 0, clock=clock(range(60)))
    b = simulate(case, lambda *args: 0, clock=clock(i * 1000 for i in range(60)))
    assert (a.placements, a.failed_placements, a.stranded_capacity_pct) == (b.placements, b.failed_placements, b.stranded_capacity_pct)
    assert a.p95_scheduling_latency_us != b.p95_scheduling_latency_us


def test_bad_inputs_fail_before_scoring():
    calls = []
    case = Case((Machine("a", (1, 1, 0)),), (Task("x", 0, 0, (1, 1, 0)),), (1, 1, 0))
    with pytest.raises(ValueError):
        simulate(case, lambda *args: calls.append(args))
    assert calls == []


def test_empty_trace_and_score_exception():
    machine = Machine("a", (1, 1, 0))
    result = simulate(Case((machine,), (), (1, 1, 0)), lambda *args: 0)
    assert result.stranded_capacity_pct == 0
    assert result.failed_placements == 0
    assert result.p95_scheduling_latency_us == 0
    case = Case((machine,), (Task("x", 0, 1, (1, 1, 0)),), (1, 1, 0))
    def broken(*args):
        raise RuntimeError("score failed")
    with pytest.raises(RuntimeError, match="score failed"):
        simulate(case, broken, clock=clock([0]))
    assert simulate(case, lambda *args: 0, clock=clock([0, 1])).placements == (("x", "a"),)


def test_numeric_score_selects_best_and_receives_only_feasible_views():
    case = Case((Machine("a", (3, 3, 1)), Machine("b", (4, 4, 1))), (
        Task("one", 0, 5, (2, 2, 1)), Task("two", 0, 5, (2, 2, 1)),
    ), (1, 1, 0))
    calls = []
    def score(task, placement):
        calls.append((task.id, placement.machine.id, placement.free))
        return placement.machine.capacity[0]
    result = simulate(case, score, clock=clock([0, 1000, 1000, 2000]))
    assert result.placements == (("one", "b"), ("two", "a"))
    assert calls == [("one", "a", (3, 3, 1)), ("one", "b", (4, 4, 1)),
                     ("two", "a", (3, 3, 1))]


@pytest.mark.parametrize(("score_a", "score_b", "winner"), [
    pytest.param(10**400, 10**400 + 1, "b", id="large-integers"),
    # Both adjacent integers round to the same float as 2**54.
    pytest.param(2**54 - 1, float(2**54), "b", id="int-below-float"),
    pytest.param(float(2**54), 2**54 + 1, "b", id="int-above-float"),
    pytest.param(2**54, float(2**54), "a", id="mixed-tie"),
    pytest.param(2.0, IntScore(3), "b", id="int-subclass"),
    pytest.param(2, FloatScore(3.5), "b", id="float-subclass"),
])
def test_numeric_score_compares_exact_values(score_a, score_b, winner):
    case = Case(
        (Machine("b", (1, 1, 0)), Machine("a", (1, 1, 0))),
        (Task("t", 0, 1, (1, 1, 0)),),
        (1, 1, 0),
    )
    scores = {"a": score_a, "b": score_b}
    result = simulate(case, lambda task, placement: scores[placement.machine.id], clock=clock([0, 1]))
    assert result.placements == (("t", winner),)


def test_clock_reversal_is_rejected():
    case = Case((Machine("a", (1, 1, 0)),), (Task("t", 0, 1, (1, 1, 0)),), (1, 1, 0))
    with pytest.raises(ValueError, match="clock"):
        simulate(case, lambda *args: 0, clock=clock([2, 1]))


def test_nearest_rank_p95_uses_all_arrivals():
    case = Case((Machine("a", (1, 1, 0)),),
                tuple(Task(str(i), i, 1, (1, 1, 0)) for i in range(20)), (1, 1, 0))
    ticks = (tick for i in range(1, 21) for tick in (0, i * 1000))
    assert simulate(case, lambda *args: 0, clock=clock(ticks)).p95_scheduling_latency_us == 19
