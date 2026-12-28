from fractions import Fraction
import math
import random

import numpy as np
import pytest

from libreevolve.problems.benchmarks.job_shop import (
    Instance, evaluate, fifo, generate_instance, most_work_remaining,
    shortest_processing_time, simulate,
)


def assert_schedule(instance, result):
    assert len(result.schedule) == sum(map(len, instance.routes))
    by_job = {}
    by_machine = {}
    for op in result.schedule:
        machine, duration = instance.routes[op.job][op.op_index]
        assert op.machine == machine and op.end - op.start == duration
        assert op.start >= 0
        by_job.setdefault(op.job, []).append(op)
        by_machine.setdefault(machine, []).append(op)
    for job, ops in by_job.items():
        ops.sort(key=lambda op: op.op_index)
        assert [op.op_index for op in ops] == list(range(len(instance.routes[job])))
        assert all(a.end <= b.start for a, b in zip(ops, ops[1:]))
    for ops in by_machine.values():
        ops.sort(key=lambda op: op.start)
        assert all(a.end <= b.start for a, b in zip(ops, ops[1:]))
    assert result.makespan == max(op.end for op in result.schedule)


def test_hand_solved_and_dispatch_changes_makespan():
    instance = Instance((((0, 3), (1, 2)), ((0, 1), (1, 4))), (5, 5), 2)
    first = simulate(instance, fifo)
    spt = simulate(instance, shortest_processing_time)
    assert first.makespan == 9
    assert spt.makespan == 7
    assert_schedule(instance, first)
    assert_schedule(instance, spt)
    result = evaluate([instance], shortest_processing_time)
    assert result.makespans == (7,)
    assert result.fifo_ratios == (9 / 7,)
    assert result.spt_ratios == (1.0,)
    assert result.mean_fifo_ratio == 9 / 7
    assert result.mean_spt_ratio == 1.0


def test_simultaneous_completions_and_five_inputs():
    instance = Instance((((0, 2), (2, 1)), ((1, 2), (2, 3))), (8, 9), 3)
    calls = []
    def priority(*args):
        calls.append(args)
        return args[0]
    result = simulate(instance, priority)
    assert_schedule(instance, result)
    assert [(x.job, x.start) for x in result.schedule if x.machine == 2] == [(1, 2), (0, 5)]
    assert (1, 1, 4, 1, 8) in calls
    assert (3, 3, 4, 1, 9) in calls
    assert all(len(call) == 5 for call in calls)


def test_fifo_ties_use_ready_time_then_job_order():
    instance = Instance((((0, 3), (1, 1)), ((1, 2), (0, 1)), ((0, 1),)), (10, 10, 10), 2)
    result = simulate(instance, fifo)
    assert [(x.job, x.op_index) for x in result.schedule if x.machine == 0] == [(0, 0), (2, 0), (1, 1)]
    assert_schedule(instance, result)


@pytest.mark.parametrize('bad', [
    float('nan'), float('inf'), -float('inf'), 'x', None, True,
    np.timedelta64(1000, 'ps'), np.timedelta64(2, 'ns'),
    np.timedelta64(1, 's'), np.timedelta64('NaT', 'ns'),
])
def test_reject_invalid_priorities(bad):
    instance = Instance((((0, 1),),), (1,), 1)
    with pytest.raises(ValueError, match='priority'):
        simulate(instance, lambda *args: bad)


@pytest.mark.parametrize("lower,higher", [
    (np.float64(2**53), 2**53 + 1),
    (np.float64(2**53), Fraction(2**53 * 3 + 1, 3)),
    (np.float32(2**24), 2**24 + 1),
    (np.int64(2**53), 2**53 + 1),
])
def test_mixed_priority_types_preserve_exact_order(lower, higher):
    instance = Instance((((0, 3), (1, 2)), ((0, 1), (1, 4))), (0, 1), 2)
    result = simulate(instance, lambda duration, remaining, load, index, due: (lower, higher)[due])
    assert result.schedule[0].job == 1
    assert result.makespan == 7
    assert_schedule(instance, result)


@pytest.mark.skipif(
    np.finfo(np.longdouble).maxexp <= np.finfo(np.float64).maxexp,
    reason="longdouble needs a wider exponent range than float64",
)
def test_longdouble_priority_beyond_float_range():
    instance = Instance((((0, 1),), ((0, 2),)), (0, 1), 1)
    large = np.longdouble("1e400")
    priorities = (int(large) - 1, large)
    result = simulate(instance, lambda *args: priorities[args[-1]])
    assert [op.job for op in result.schedule] == [1, 0]
    assert_schedule(instance, result)


def test_large_fraction_priorities_preserve_exact_order():
    instance = Instance((((0, 1),), ((0, 2),)), (0, 1), 1)
    result = simulate(
        instance, lambda duration, remaining, load, index, due: Fraction(10**400 + due, 3)
    )
    assert [op.job for op in result.schedule] == [1, 0]
    assert_schedule(instance, result)


def test_large_integer_priorities_and_evaluation():
    duration = 10**400
    instance = Instance((((0, duration),),), (0,), 1)
    for rule in (shortest_processing_time, most_work_remaining):
        result = simulate(instance, rule)
        assert result.makespan == duration
        assert_schedule(instance, result)
    evaluation = evaluate([instance], fifo)
    assert evaluation.makespans == (duration,)
    assert evaluation.fifo_ratios == (1.0,)
    assert evaluation.spt_ratios == (1.0,)


@pytest.mark.parametrize('routes,due,machines', [
    ((), (), 1), ((((0, 1),),), (), 1), (((),), (1,), 1),
    ((((0, 0),),), (1,), 1), ((((0, 1.5),),), (1,), 1),
    ((((1, 1),),), (1,), 1), ((((True, 1),),), (1,), 1),
    ((((0, 1),),), (float('nan'),), 1), ((((0, 1),),), (1,), 0),
])
def test_invalid_instances(routes, due, machines):
    with pytest.raises(ValueError):
        Instance(routes, due, machines)


@pytest.mark.parametrize('size', [6, 10])
def test_seeded_baselines_and_local_rng(size):
    random.seed(42)
    expected = random.random()
    random.seed(42)
    instance = generate_instance(size, size, seed=123)
    assert random.random() == expected
    assert instance == generate_instance(size, size, seed=123)
    assert instance != generate_instance(size, size, seed=124)
    assert all(sorted(m for m, _ in route) == list(range(size)) for route in instance.routes)
    expected_makespans = {6: (130, 144, 129), 10: (221, 226, 196)}
    for rule, expected_makespan in zip(
        (fifo, shortest_processing_time, most_work_remaining), expected_makespans[size]
    ):
        result = simulate(instance, rule)
        assert result.makespan == expected_makespan
        assert_schedule(instance, result)
        assert result == simulate(instance, rule)
        score = evaluate([instance], rule)
        assert math.isfinite(score.mean_fifo_ratio) and math.isfinite(score.mean_spt_ratio)


def test_evaluate_mean_of_individual_ratios_and_empty_corpus():
    cases = [Instance((((0, 3), (1, 2)), ((0, 1), (1, 4))), (5, 5), 2),
             Instance((((0, 2),),), (2,), 1)]
    result = evaluate(cases, shortest_processing_time)
    assert result.mean_fifo_ratio == pytest.approx((9 / 7 + 1) / 2)
    with pytest.raises(ValueError):
        evaluate([], fifo)
