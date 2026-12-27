import math

import pytest

from libreevolve.llm.bandit_policies import (
    CounterRng,
    epsilon_greedy_select,
    ucb1_tuned_score,
    ucb1_tuned_select,
)


def test_tuned_score_uses_observed_second_moment():
    # With s=1000 and t=2000, the uncertainty term is below the 1/4 cap
    # for constant rewards but reaches it for alternating 0/1 rewards.
    log_t = math.log(2000)
    low = [0.5] * 1000
    high = [0.0, 1.0] * 500
    assert ucb1_tuned_score(low, 2000) == pytest.approx(
        0.5 + math.sqrt(log_t / 1000 * math.sqrt(2 * log_t / 1000))
    )
    assert ucb1_tuned_score(high, 2000) == pytest.approx(
        0.5 + math.sqrt(log_t / 1000 * 0.25)
    )
    assert ucb1_tuned_select([low, high], [1, 0]) == 1


def test_tuned_cold_start_ties_and_available_indices():
    assert math.isinf(ucb1_tuned_score([], 0))
    assert ucb1_tuned_select([[0.5], [], []], [2, 1]) == 1
    assert ucb1_tuned_select([[0.5], [0.5], []], [1, 0]) == 0
    assert ucb1_tuned_select([[], [1]], [1]) == 1


def test_epsilon_endpoints_and_cold_start():
    rng = CounterRng(123)
    observations = [[0.5], [], [1.0]]
    assert epsilon_greedy_select(observations, [2, 0], 0, rng) == 2
    assert epsilon_greedy_select([[], []], [1, 0], 0, rng) == 0
    assert rng.draws == 0
    choices = [epsilon_greedy_select(observations, [2, 0], 1, rng) for _ in range(40)]
    assert set(choices) == {0, 2}
    assert rng.draws == 40


def test_rng_restored_counter_replays_mixed_choices():
    rng = CounterRng(7)
    observations = [[0.1], [0.9], []]
    for _ in range(10):
        epsilon_greedy_select(observations, [2, 0, 1], 0.5, rng)
    snapshot = rng.snapshot()
    restored = CounterRng(snapshot['seed'], snapshot['draws'])
    first = [epsilon_greedy_select(observations, [2, 0, 1], 0.5, rng) for _ in range(100)]
    second = [epsilon_greedy_select(observations, [2, 0, 1], 0.5, restored) for _ in range(100)]
    assert first == second
    assert rng.draws == restored.draws


@pytest.mark.parametrize('reward', [-0.1, 1.1, float('nan'), float('inf'), True, '0.5'])
def test_invalid_rewards_rejected_without_rng_draws(reward):
    rng = CounterRng(1)
    with pytest.raises(ValueError):
        ucb1_tuned_score([reward], 1)
    with pytest.raises(ValueError):
        ucb1_tuned_select([[0.5], [reward]], [0, 1])
    with pytest.raises(ValueError):
        epsilon_greedy_select([[0.5], [reward]], [0, 1], 1, rng)
    assert rng.draws == 0


@pytest.mark.parametrize('eligible', [[], [-1], [2], [True], [0, 0]])
def test_invalid_candidates_rejected_without_draws(eligible):
    rng = CounterRng(1)
    with pytest.raises(ValueError):
        ucb1_tuned_select([[0.5], [0.5]], eligible)
    with pytest.raises(ValueError):
        epsilon_greedy_select([[0.5], [0.5]], eligible, 1, rng)
    assert rng.draws == 0


@pytest.mark.parametrize('epsilon', [-1, 1.1, float('nan'), float('inf'), True, '0.1'])
def test_invalid_epsilon_rejected_without_draws(epsilon):
    rng = CounterRng(1)
    with pytest.raises(ValueError):
        epsilon_greedy_select([[0.5]], [0], epsilon, rng)
    assert rng.draws == 0


def test_invalid_horizon():
    for total in (0, -1, 0.5, True):
        with pytest.raises(ValueError):
            ucb1_tuned_score([0.5], total)
    with pytest.raises(ValueError):
        ucb1_tuned_score([0.5, 0.5], 1)
