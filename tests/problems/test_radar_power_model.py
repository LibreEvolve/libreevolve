"""Offline numerical and validation checks for the synthetic power model."""
import numpy as np
import pytest

from libreevolve.problems.benchmarks.radar_power import Scenario, score_allocation


def scenario():
    return Scenario(gain=[[2, 1], [1, 3]], interference=[[0, 1], [2, 0]], noise=[1, 2])


def test_hand_computed_sinr_and_fairness():
    result = score_allocation([1, 2], [scenario()], caps=[1, 2], budget=3)
    assert result.is_valid
    assert result.worst_sinr == pytest.approx(4 / 3)
    # SINRs are 4/3 and 7/4, so min / max is 16/21.
    assert result.fairness == pytest.approx(16 / 21)


def test_zero_power_and_binding_cap():
    zero = score_allocation([0, 0], [scenario()], caps=[1, 2], budget=3)
    assert zero.is_valid and zero.worst_sinr == 0 and zero.fairness == 1
    assert score_allocation([1, 2], [scenario()], caps=[1, 2], budget=3).is_valid
    assert not score_allocation([1.01, 1], [scenario()], caps=[1, 2], budget=3).is_valid


def test_redistribution_improves_worst_target_and_explicit_scenarios():
    train = Scenario(gain=[[1, 0], [0, 3]], interference=[[0, 0], [0, 0]], noise=[1, 1])
    holdout = Scenario(gain=[[1, 0], [0, 1]], interference=[[0, 0], [0, 0]], noise=[1, 1])
    equal = score_allocation([1, 1], [train], caps=[2, 2], budget=2)
    redistributed = score_allocation([1.5, 0.5], [train], caps=[2, 2], budget=2)
    assert redistributed.worst_sinr > equal.worst_sinr
    assert score_allocation([1.5, 0.5], [holdout], caps=[2, 2], budget=2).worst_sinr == 0.5
    assert score_allocation([1.5, 0.5], [train, holdout], caps=[2, 2], budget=2).worst_sinr == 0.5


@pytest.mark.parametrize("allocation", [[True, 1], [1, False], [1, float('nan')], [1, float('inf')], [-1, 1], [1, 2.01], [2, 2], [1], [[1, 1]], ['1', 1], [1+0j, 1], None])
def test_invalid_allocations(allocation):
    result = score_allocation(allocation, [scenario()], caps=[2, 2], budget=3)
    assert not result.is_valid
    assert result.worst_sinr is None and result.fairness is None


@pytest.mark.parametrize("bad", [
    Scenario(gain=[], interference=[], noise=[]),
    Scenario(gain=[[1, 2]], interference=[[0]], noise=[1]),
    Scenario(gain=[[1, 2]], interference=[[0, 0]], noise=[0]),
    Scenario(gain=[[1, -2]], interference=[[0, 0]], noise=[1]),
    Scenario(gain=[[1, 2]], interference=[[0, float('inf')]], noise=[1]),
])
def test_invalid_scenarios_raise(bad):
    with pytest.raises(ValueError):
        score_allocation([1, 1], [bad], caps=[2, 2], budget=2)


@pytest.mark.parametrize("caps,budget", [([1], 2), ([1, -1], 2), ([1, float('nan')], 2), ([1, 1], -1), ([1, 1], float('inf')), ([True, 1], 2), ([1, 1], True)])
def test_invalid_constraints_raise(caps, budget):
    with pytest.raises(ValueError):
        score_allocation([1, 1], [scenario()], caps=caps, budget=budget)


def test_empty_and_inconsistent_scenarios_raise():
    with pytest.raises(ValueError):
        score_allocation([1, 1], [], caps=[1, 1], budget=2)
    with pytest.raises(ValueError):
        score_allocation([1, 1], [scenario(), Scenario([[1]], [[0]], [1])], caps=[1, 1], budget=2)


def test_overflow_is_not_a_valid_score():
    huge = Scenario([[1e308]], [[0]], [1e-308])
    assert not score_allocation([1e308], [huge], caps=[1e308], budget=1e308).is_valid
