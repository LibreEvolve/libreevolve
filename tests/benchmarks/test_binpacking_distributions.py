import itertools
import random

import pytest

from libreevolve.problems.benchmarks.binpacking_control import HoldoutCase, verify_packing
from libreevolve.problems.benchmarks.binpacking_distributions import (
    best_fit, compare_packings, distribution_splits, first_fit, l2_bound, volume_bound,
)


def optimum(items, capacity):
    loads = []
    best = len(items)

    def search(index):
        nonlocal best
        if index == len(items):
            best = min(best, len(loads))
            return
        for i in range(len(loads)):
            if loads[i] + items[index] <= capacity:
                loads[i] += items[index]
                search(index + 1)
                loads[i] -= items[index]
        if len(loads) < best:
            loads.append(items[index])
            search(index + 1)
            loads.pop()

    search(0)
    return best


def test_bounds_against_exhaustive_tiny_instances():
    for capacity in range(2, 8):
        for n in range(6):
            for items in itertools.combinations_with_replacement(range(1, capacity + 1), n):
                case = HoldoutCase(items, capacity, 'tiny')
                assert volume_bound(case) <= l2_bound(case) <= optimum(items, capacity)
    case = HoldoutCase((6, 6, 6), 10, 'tiny')
    assert volume_bound(case) == 2
    assert l2_bound(case) == 3


def test_reference_packings_and_family_ratios():
    cases = (HoldoutCase((6, 4, 6, 4), 10, 'a'),
             HoldoutCase((6, 6, 6), 10, 'b'))
    for pack in (first_fit, best_fit):
        outputs = [pack(case) for case in cases]
        assert all(verify_packing(result, case) is None for case, result in zip(cases, outputs))
        assert [len(result) for result in outputs] == [2, 3]
        report = compare_packings(cases, outputs)
        assert report['a']['ratio'] == 1
        assert report['b']['volume_bound'] == 2
        assert report['b']['l2_bound'] == 3
        assert report['b']['ratio'] == 1


def test_reproducible_isolated_splits():
    state = random.getstate()
    training, reporting = distribution_splits(11, 12, cases_per_family=8)
    assert random.getstate() == state
    assert (training, reporting) == distribution_splits(11, 12, cases_per_family=8)
    assert training != distribution_splits(13, 12, cases_per_family=8)[0]
    assert reporting == distribution_splits(13, 12, cases_per_family=8)[1]
    assert not set(training) & set(reporting)
    assert {c.family for c in training} == {'uniform', 'weibull', 'triplet'}
    for family in ('uniform', 'weibull', 'triplet'):
        group = [c for c in training if c.family == family]
        assert len({len(c.items) for c in group}) > 1
        assert all(0 < item <= c.capacity for c in group for item in c.items)
        if family == 'triplet':
            assert all(sum(c.items) == c.capacity * (len(c.items) // 3) for c in group)
            assert all(len(first_fit(c)) >= len(c.items) // 3 for c in group)
    with pytest.raises(ValueError):
        distribution_splits(11, 11)
    for seed in (-1, True, 2**63):
        with pytest.raises(ValueError):
            distribution_splits(seed, 12)
    with pytest.raises(ValueError):
        distribution_splits(11, 12, cases_per_family=0)


def test_invalid_packings_fail_without_partial_report():
    cases = (HoldoutCase((6, 4), 10, 'a'), HoldoutCase((5,), 10, 'b'))
    for results in ([[[6, 4]]], [[[6, 4]], [[6]]], [[[6, 4]], [[5], []]],
                    [[[6, 4]], [[True]]], [[[6, 4]], [[5, 5]]]):
        with pytest.raises(ValueError):
            compare_packings(cases, results)


def test_fit_choice_and_empty_case():
    case = HoldoutCase((2, 2, 7, 2), 10, 'choice')
    assert first_fit(case) == [[2, 2, 2], [7]]
    assert best_fit(case) == [[2, 2], [7, 2]]
    empty = HoldoutCase((), 10, 'empty')
    assert compare_packings((empty,), ([],))['empty']['ratio'] == 1
    with pytest.raises(ValueError):
        first_fit(HoldoutCase((0,), 10, 'bad'))
