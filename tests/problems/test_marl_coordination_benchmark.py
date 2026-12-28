"""Offline checks for the repeated matrix game simulator."""
import random
import sys

import numpy as np
import pytest

from libreevolve.problems.benchmarks.marl_coordination import run_game


PAYOFFS = [[[3, 0], [5, 1]], [[3, 5], [0, 1]]]


def choose(state, rng):
    return state["actions"][state["round"]]


def update(state, actions, rewards, rng):
    state["round"] += 1


def policy(actions):
    return {"actions": actions, "round": 0}


def test_hand_calculated_trace_and_simultaneous_updates():
    states = [policy([0, 1, 0]), policy([1, 0, 0])]
    result = run_game(PAYOFFS, 3, 42, (choose, choose), (update, update), states)
    assert result.actions == ((0, 1), (1, 0), (0, 0))
    assert result.rewards == ((0.0, 5.0), (5.0, 0.0), (3.0, 3.0))
    assert result.mean_team_reward == pytest.approx(16 / 3)
    # Best fixed action gives 11 for each player, versus 8 actually earned.
    assert result.external_regret == pytest.approx((3, 3))
    assert states == [policy([0, 1, 0]), policy([1, 0, 0])]


def test_scores_preserve_small_terms_when_large_rewards_cancel():
    large = 2**53
    payoffs = [[[large, 1], [large, 2]], [[-large, 0], [-large, 0]]]
    result = run_game(payoffs, 2, 0, (choose, choose), (update, update),
                      (policy([0, 0]), policy([0, 1])))
    assert result.mean_team_reward == 0.5
    assert result.external_regret == (1, large)


def test_team_mean_rounds_only_after_division():
    payoffs = [[[2**53, 1, 0]], [[0, 0, 0]]]
    result = run_game(payoffs, np.int64(3), 0, (choose, choose), (update, update),
                      (policy([0, 0, 0]), policy([0, 1, 2])))
    assert result.mean_team_reward == 3002399751580331


def unexpected_callback(*args):
    pytest.fail("unexpected policy callback")


@pytest.mark.parametrize("level", ["game", "table", "row", "scalar"])
def test_masked_payoffs_rejected_before_callbacks(level):
    game = np.ma.array([[[100], [1]], [[0], [0]]], mask=False)
    game[0, 0, 0] = np.ma.masked
    payoffs = {
        "game": game,
        "table": (game[0], game[1]),
        "row": [list(game[0]), list(game[1])],
        "scalar": [[[np.ma.array(100, mask=True)], [1]], [[0], [0]]],
    }[level]
    with pytest.raises(ValueError, match="payoffs"):
        run_game(payoffs, 1, 0, (unexpected_callback,) * 2, (unexpected_callback,) * 2, ({}, {}))


@pytest.mark.parametrize("payoffs", [
    [[[2**53], [2**53 + 1]], [[-(2**53)], [-(2**53)]]],
    [[[2**53], [2**53 + 1]], [[0.0], [0.0]]],
    [[[np.array(2**53)], [np.array(2**53 + 1)]], [[-(2**53)], [-(2**53)]]],
])
def test_lossy_integer_payoffs_rejected_before_callbacks(payoffs):
    with pytest.raises(ValueError, match="payoffs"):
        run_game(payoffs, 1, 0, (unexpected_callback,) * 2, (unexpected_callback,) * 2, ({}, {}))


@pytest.mark.skipif(np.finfo(np.longdouble).nmant <= np.finfo(np.float64).nmant,
                    reason="longdouble has no extra precision")
@pytest.mark.parametrize("representation", ["scalars", "matrix", "zero_dimensional"])
def test_lossy_wide_float_payoffs_rejected_before_callbacks(representation):
    d = np.longdouble(2) ** -60
    payoffs = [[[np.longdouble(1) + d], [np.longdouble(1) + 2*d]],
               [[-1], [-1]]]
    if representation == "zero_dimensional":
        payoffs[0] = [[np.array(row[0])] for row in payoffs[0]]
    elif representation == "matrix":
        payoffs = np.array(payoffs, dtype=np.longdouble)
    with pytest.raises(ValueError, match="payoffs"):
        run_game(payoffs, 1, 0, (unexpected_callback,) * 2, (unexpected_callback,) * 2, ({}, {}))


def test_exact_wide_float_payoffs_are_accepted():
    payoffs = np.array([[[1], [2]], [[-1], [-1]]], dtype=np.longdouble)
    result = run_game(payoffs, 1, 0, (choose, choose), (update, update),
                      (policy([0]), policy([0])))
    assert result.mean_team_reward == 0
    assert result.external_regret == (1, 0)


def test_large_finite_mean_and_regret_do_not_overflow_intermediate_sum():
    result = run_game([[[1e308]], [[0.0]]], 2, 0,
                      (choose, choose), (update, update),
                      (policy([0, 0]), policy([0, 0])))
    assert result.mean_team_reward == 1e308
    assert result.external_regret == (0, 0)


def test_regret_cancellation_survives_intermediate_overflow():
    payoffs = [[[1e308, -1e308], [-1e308, 1e308]], [[0, 0], [0, 0]]]
    result = run_game(payoffs, 2, 0, (choose, choose), (update, update),
                      (policy([1, 1]), policy([0, 1])))
    assert result.mean_team_reward == 0
    assert result.external_regret == (0, 0)


def test_exact_large_integer_payoffs_are_accepted():
    large = 2**54
    result = run_game([[[large]], [[-large]]], 1, 0,
                      (choose, choose), (update, update),
                      (policy([0]), policy([0])))
    assert result.mean_team_reward == 0
    assert result.external_regret == (0, 0)


def test_unrepresentable_final_score_is_rejected():
    with pytest.raises(ValueError, match="scores are not finite"):
        run_game([[[1e308]], [[1e308]]], 1, 0,
                 (choose, choose), (update, update),
                 (policy([0]), policy([0])))


@pytest.mark.parametrize("sign", [1, -1])
def test_team_mean_rejects_exact_value_just_outside_float_range(sign):
    maximum = sys.float_info.max
    with pytest.raises(ValueError, match="scores are not finite"):
        run_game([[[sign * maximum]], [[sign * float(2**969)]]], 1, 0,
                 (choose, choose), (update, update), (policy([0]), policy([0])))


@pytest.mark.parametrize("player", [0, 1])
@pytest.mark.parametrize("fallback", [False, True])
def test_regret_rejects_exact_value_just_outside_float_range(player, fallback):
    maximum, delta = sys.float_info.max, float(2**969)
    if fallback:
        own = [[maximum, -maximum], [-maximum, -delta]]
        other = [[0, 0], [0, 0]]
        actions = ([1, 1], [0, 1])
    else:
        own = [[maximum], [-delta]]
        other = [[0], [0]]
        actions = ([1], [0])
    if player == 1:
        own = np.array(own).T
        other = np.array(other).T
        actions = actions[::-1]
    payoffs = (own, other) if player == 0 else (other, own)
    with pytest.raises(ValueError, match="scores are not finite"):
        run_game(payoffs, len(actions[0]), 0, (choose, choose), (update, update),
                 tuple(policy(a) for a in actions))


def test_scores_at_float_boundary_are_accepted():
    maximum = sys.float_info.max
    result = run_game([[[maximum], [0]], [[0], [0]]], 1, 0,
                      (choose, choose), (update, update), (policy([1]), policy([0])))
    assert result.external_regret == (maximum, 0)
    result = run_game([[[maximum]], [[0]]], 1, 0,
                      (choose, choose), (update, update), (policy([0]), policy([0])))
    assert result.mean_team_reward == maximum


def test_cooperative_equilibrium_and_separate_player_state():
    shared = policy([0, 0, 0])
    result = run_game([[[4, 0], [0, 2]]] * 2, 3, 1,
                      (choose, choose), (update, update), (shared, shared))
    assert result.mean_team_reward == 8
    assert result.external_regret == (0, 0)
    assert shared["round"] == 0


def test_randomness_is_local_reproducible_and_state_is_fresh():
    def stochastic(state, rng):
        state.append(1)
        return int(rng.integers(2))

    def noop(state, actions, rewards, rng):
        pass

    states = ([], [])
    random.seed(99)
    np.random.seed(99)
    expected = (random.random(), np.random.random())
    random.seed(99)
    np.random.seed(99)
    first = run_game(PAYOFFS, 30, 7, (stochastic, stochastic), (noop, noop), states)
    assert (random.random(), np.random.random()) == expected
    assert first == run_game(PAYOFFS, 30, 7, (stochastic, stochastic), (noop, noop), states)
    assert first.actions != run_game(PAYOFFS, 30, 8, (stochastic, stochastic), (noop, noop), states).actions
    assert states == ([], [])


def test_no_update_until_both_actions_collected():
    events = []
    def select(state, rng):
        events.append("select")
        return 0
    def record(state, actions, rewards, rng):
        events.append("update")
    run_game(PAYOFFS, 2, 0, (select, select), (record, record), ({}, {}))
    assert events == ["select", "select", "update", "update"] * 2


@pytest.mark.parametrize("payoffs", [[], [[[1]]], [[[1], [2]], [[1, 2]]],
    [[[1, 2], [3]], [[1, 2], [3, 4]]], [[[float('nan')]], [[0]]],
    [[[float('inf')]], [[0]]], [[[1j]], [[0]]], [[[]], [[]]]])
def test_bad_payoffs_rejected_before_callbacks(payoffs):
    called = []
    def select(state, rng):
        called.append(True)
        return 0
    with pytest.raises(ValueError):
        run_game(payoffs, 1, 0, (select, select), (update, update), ({}, {}))
    assert not called


@pytest.mark.parametrize("horizon", [0, -1, True, 1.5, float('nan'), '2',
                                     np.timedelta64(1, 'ns'), np.ma.array(1, mask=True)])
def test_invalid_horizons(horizon):
    with pytest.raises(ValueError, match="horizon"):
        run_game(PAYOFFS, horizon, 0, (unexpected_callback,) * 2, (unexpected_callback,) * 2, ({}, {}))


@pytest.mark.parametrize("action", [True, False, -1, 2, 0.0, float('nan'), '0',
                                    np.bool_(True), np.timedelta64(1, 'ns'), np.ma.array(1, mask=True)])
@pytest.mark.parametrize("player", [0, 1])
def test_bad_actions_rejected_without_updates(action, player):
    updated = []
    def bad(state, rng):
        return action
    def good(state, rng):
        return 0
    def record(state, actions, rewards, rng):
        updated.append(True)
    choices = [good, good]
    choices[player] = bad
    with pytest.raises(ValueError, match=f"invalid action for player {player}"):
        run_game(PAYOFFS, 1, 0, choices, (record, record), ({}, {}))
    assert not updated


def test_rectangular_games_and_negative_external_regret():
    payoffs = [[[0, 2, 0], [3, 0, 4]], [[1, 0, 2], [0, 3, 1]]]
    result = run_game(payoffs, 2, 0, (choose, choose), (update, update),
                      (policy([0, 1]), policy([1, 2])))
    assert result.rewards == ((2, 0), (4, 1))
    assert result.external_regret == (-2, 2)
