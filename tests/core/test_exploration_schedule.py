"""Offline contract for the standalone exploration policy."""

import math

import pytest

from libreevolve.core.exploration_schedule import ExplorationScheduler, _exploration_history


@pytest.mark.parametrize("ratio", [0.0, 0.02, 0.5, 0.95, 1.0])
def test_constant_preserves_ratio_outside_decay_bounds(ratio):
    policy = ExplorationScheduler(mode="constant", ratio=ratio, minimum=0.1, maximum=0.8)
    assert [policy.ratio_at(g, 5, 10) for g in range(5)] == [ratio] * 5


@pytest.mark.parametrize("mode", ["linear_decay", "cosine_anneal"])
def test_decay_endpoints_and_midpoint(mode):
    policy = ExplorationScheduler(mode=mode, minimum=0.2, maximum=0.8)
    assert policy.ratio_at(0, 5, 0) == 0.8
    assert policy.ratio_at(2, 5, 0) == pytest.approx(0.5)
    assert policy.ratio_at(4, 5, 0) == 0.2
    assert policy.ratio_at(0, 1, 0) == 0.8


@pytest.mark.parametrize("mode", ["linear_decay", "cosine_anneal"])
def test_decay_keeps_small_positive_floor(mode):
    policy = ExplorationScheduler(mode=mode, minimum=1e-17, maximum=1.0)
    assert policy.ratio_at(0, 2, 0) == 1.0
    assert policy.ratio_at(1, 2, 0) == 1e-17
    assert policy.ratio_at(0, 1, 0) == 1.0
    # Extremely long horizons can round intermediate progress to 1.0.
    horizon = 10**20
    assert policy.minimum <= policy.ratio_at(horizon - 2, horizon, 0) <= policy.maximum


def test_decay_curves_differ_between_endpoints():
    linear = ExplorationScheduler(mode="linear_decay")
    cosine = ExplorationScheduler(mode="cosine_anneal")
    assert cosine.ratio_at(1, 5, 0) > linear.ratio_at(1, 5, 0)


def test_plateau_threshold_recovery_and_resume():
    policy = ExplorationScheduler(mode="plateau_boost", ratio=0.3, maximum=0.8, plateau_generations=3)
    inputs = [(0, 8, 0), (1, 8, 2), (2, 8, 3), (3, 8, 4), (4, 8, 0)]
    expected = [0.3, 0.3, 0.8, 0.8, 0.3]
    assert [policy.ratio_at(*args) for args in inputs] == expected
    resumed = ExplorationScheduler(mode="plateau_boost", ratio=0.3, maximum=0.8, plateau_generations=3)
    assert [resumed.ratio_at(*args) for args in reversed(inputs)] == expected[::-1]
    assert policy.ratio_at(*inputs[2]) == resumed.ratio_at(*inputs[2])


def test_plateau_never_reduces_base_ratio():
    policy = ExplorationScheduler(mode="plateau_boost", ratio=0.9, maximum=0.8)
    assert policy.ratio_at(0, 1, 5) == 0.9


def test_exploration_history_uses_end_of_generation_results_without_lookahead():
    policy = ExplorationScheduler(mode="plateau_boost", ratio=0.3, maximum=0.8, plateau_generations=2)
    rows = _exploration_history(policy, 5, [1, 1, 1, 2, 2])
    assert [row["generation"] for row in rows] == [0, 1, 2, 3, 4]
    assert [row["generations_since_improvement"] for row in rows] == [0, 0, 1, 2, 0]
    assert [row["effective_explore_ratio"] for row in rows] == [0.3, 0.3, 0.3, 0.8, 0.3]


@pytest.mark.parametrize("mode", ["linear_decay", "cosine_anneal", "plateau_boost"])
def test_exploration_history_prefix_is_stable_at_fixed_horizon(mode):
    policy = ExplorationScheduler(mode=mode, ratio=0.3, minimum=0.1, maximum=0.8, plateau_generations=2)
    short = _exploration_history(policy, 6, [1, 1, 1])
    full = _exploration_history(policy, 6, [1, 1, 1, 2, 2, 2])
    assert full[: len(short)] == short


@pytest.mark.parametrize("ratio", [0.0, 0.3, 0.8, 1.0])
def test_exploration_history_constant_ratio_is_exact(ratio):
    policy = ExplorationScheduler(mode="constant", ratio=ratio, minimum=0.2, maximum=0.8)
    rows = _exploration_history(policy, 5, [1, 1, 2, 2, 2])
    assert [row["effective_explore_ratio"] for row in rows] == [ratio] * 5


@pytest.mark.parametrize("horizon", [0, -1, 1.5, True, None])
def test_exploration_history_rejects_invalid_horizon(horizon):
    with pytest.raises(ValueError):
        _exploration_history(ExplorationScheduler(), horizon, [])


def test_exploration_history_rejects_too_many_observations():
    with pytest.raises(ValueError):
        _exploration_history(ExplorationScheduler(), 2, [1, 1, 1])


@pytest.mark.parametrize("bests", [[1, 0], [1, math.nan], [1, math.inf], [1, -math.inf], [True], ["1"]])
def test_exploration_history_rejects_invalid_best_values(bests):
    with pytest.raises(ValueError):
        _exploration_history(ExplorationScheduler(), 5, bests)


@pytest.mark.parametrize("setting", ["ratio", "minimum", "maximum"])
@pytest.mark.parametrize("bad", [math.nan, math.inf, -math.inf, -0.1, 1.1, True, "0.5", None])
def test_reject_invalid_ratio_settings(setting, bad):
    with pytest.raises(ValueError):
        ExplorationScheduler(**{setting: bad})


def test_reject_inverted_bounds_and_unknown_mode():
    with pytest.raises(ValueError):
        ExplorationScheduler(minimum=0.8, maximum=0.2)
    with pytest.raises(ValueError):
        ExplorationScheduler(mode="unknown")
    with pytest.raises(ValueError):
        ExplorationScheduler(mode=[])


@pytest.mark.parametrize("bad", [0, -1, 1.5, True, None])
def test_reject_invalid_plateau_threshold(bad):
    with pytest.raises(ValueError):
        ExplorationScheduler(plateau_generations=bad)


@pytest.mark.parametrize("args", [(-1, 5, 0), (5, 5, 0), (0, 0, 0), (0, -1, 0), (0, 5, -1), (True, 5, 0), (0, 5.0, 0), (0, 5, False)])
def test_reject_invalid_counts(args):
    with pytest.raises(ValueError):
        ExplorationScheduler().ratio_at(*args)
