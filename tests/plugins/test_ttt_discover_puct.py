from fractions import Fraction
import math
import sys

import numpy as np
import pytest

from libreevolve.plugins.ttt_discover import StateStats, entropic_weights, select_state


def test_exploration_and_breakthrough():
    states = {
        "popular": StateStats(prior=0.5, visits=100, max_reward=0.8, mean_reward=0.8),
        "overlooked": StateStats(prior=0.5),
    }
    assert select_state(states, c_puct=2.0) == "overlooked"
    states["overlooked"] = states["overlooked"].record(5.0)
    assert select_state(states, c_puct=0.1, value="max") == "overlooked"
    states["overlooked"] = states["overlooked"].record(1.0)
    assert states["overlooked"].mean_reward == 3.0
    assert states["overlooked"].max_reward == 5.0
    assert states["overlooked"].visits == 2


def test_value_modes_and_deterministic_initial_ties():
    states = {"z": StateStats(0.5), "a": StateStats(0.5)}
    assert select_state(states) == select_state(dict(reversed(list(states.items())))) == "a"
    assert select_state({"a": StateStats(0.1), "z": StateStats(0.9)}) == "z"
    states = {"a": StateStats(0.5, 2, 8, 1), "b": StateStats(0.5, 2, 4, 3)}
    assert select_state(states, c_puct=0, value="max") == "a"
    assert select_state(states, c_puct=0, value="mean") == "b"


@pytest.mark.parametrize("value", ["max", "mean"])
@pytest.mark.parametrize("reverse", [False, True])
def test_sustained_tree_exploration_and_exploitation(value, reverse):
    items = [("a", StateStats(0.5)), ("b", StateStats(0.5))]
    if reverse:
        items.reverse()
    states = dict(items)
    transcript = []
    for reward in (1, 1, 1, 3, -3):
        before = states.copy()
        selected = select_state(states, c_puct=2, value=value)
        assert states == before
        transcript.append(selected)
        states[selected] = states[selected].record(reward)

    assert transcript == ["a", "a", "a", "b", "b"]
    assert states["a"].visits == 3
    assert states["b"].visits == 2
    assert states["b"].mean_reward == 0
    expected_final = "b" if value == "max" else "a"
    assert select_state(states, c_puct=2, value=value) == expected_final


def test_tree_sibling_maps_keep_exploration_visits_independent():
    branches = {
        "a": {"a1": StateStats(0.5), "a2": StateStats(0.5)},
        "b": {"b1": StateStats(0.5), "b2": StateStats(0.5)},
    }
    untouched_branch = branches["b"].copy()
    selected = select_state(branches["a"], c_puct=2)
    branches["a"][selected] = branches["a"][selected].record(1)

    assert sum(state.visits for state in branches["a"].values()) == 1
    assert branches["b"] == untouched_branch
    assert sum(state.visits for state in branches["b"].values()) == 0
    assert select_state(branches["b"], c_puct=2) == "b1"


def test_entropic_weights_stable_and_high_tail():
    weights = entropic_weights([0, 1, 4], temperature=1)
    assert sum(weights) == pytest.approx(1)
    assert weights[2] / weights[1] > weights[1] / weights[0]
    assert entropic_weights([7, 7, 7]) == pytest.approx([1 / 3] * 3)
    assert entropic_weights([-sys.float_info.max, sys.float_info.max], temperature=1e-300) == [0, 1]
    extreme = entropic_weights([-sys.float_info.max, sys.float_info.max], temperature=sys.float_info.max)
    assert extreme[0] == pytest.approx(1 / (1 + math.exp(2)))
    assert entropic_weights([]) == []


@pytest.mark.parametrize("prior", [-1, 1.1, float('nan'), float('inf'), True])
def test_invalid_priors(prior):
    with pytest.raises(ValueError):
        StateStats(prior)


@pytest.mark.parametrize("visits", [-1, 1.5, True, sys.maxsize + 1])
def test_invalid_counts(visits):
    with pytest.raises(ValueError):
        StateStats(0.5, visits)


@pytest.mark.parametrize("reward", [float('nan'), float('inf'), -float('inf'), True])
def test_invalid_reward_does_not_change_state(reward):
    state = StateStats(0.5).record(1)
    with pytest.raises(ValueError):
        state.record(reward)
    assert state == StateStats(0.5, 1, 1, 1)
    with pytest.raises(ValueError):
        entropic_weights([1, reward])


def test_invalid_arguments_and_statistics():
    for args in [(0.5, 0, 1, 0), (0.5, 1, None, None), (0.5, 1, 1, 2), (0.5, 1, math.inf, 1)]:
        with pytest.raises(ValueError):
            StateStats(*args)
    for temp in [0, -1, math.inf, math.nan, True]:
        with pytest.raises(ValueError):
            entropic_weights([1], temperature=temp)
    for kwargs in [{"value": "bad"}, {"c_puct": -1}, {"c_puct": math.inf}]:
        with pytest.raises(ValueError):
            select_state({"x": StateStats(1)}, **kwargs)
    with pytest.raises(ValueError):
        select_state({})


def test_extreme_mean_stays_finite():
    state = StateStats(1).record(sys.float_info.max).record(-sys.float_info.max)
    assert state.mean_reward == 0
    state = StateStats(1).record(sys.float_info.max).record(sys.float_info.max)
    assert state.mean_reward == pytest.approx(sys.float_info.max)
    state = state.record(-sys.float_info.max)
    assert state.mean_reward == pytest.approx(sys.float_info.max / 3)


def test_one_visit_requires_equal_mean_and_maximum():
    with pytest.raises(ValueError):
        StateStats(0.5, 1, 10, 0)


def test_mean_selection_after_cancelling_rewards():
    state = StateStats(0.5)
    for reward in (1e16, 1e16, -2e16):
        state = state.record(reward)
    assert state.mean_reward == 0
    assert select_state({"candidate": state, "competitor": StateStats(0.5, 1, -0.5, -0.5)},
                        c_puct=0, value="mean") == "candidate"


@pytest.mark.parametrize("reward", [0.7, -0.7])
def test_repeated_reward_preserves_mean_selection_tie(reward):
    state = StateStats(0.5)
    for _ in range(3):
        state = state.record(reward)
    assert state.mean_reward == reward
    assert select_state({"b": StateStats(0.5).record(reward), "a": state},
                        c_puct=0, value="mean") == "a"


def test_overflowing_exploration_can_cancel_negative_value():
    maximum = sys.float_info.max
    states = {"a": StateStats(1, 1, -maximum, -maximum),
              "b": StateStats(0, 15, 0, 0)}
    assert select_state(states, c_puct=maximum) == "a"


def test_unvisited_state_can_win_above_float_range():
    states = {"a": StateStats(1), "b": StateStats(0, 4, 0, 0)}
    assert select_state(states, c_puct=sys.float_info.max) == "a"


def test_proportional_priors_tie_in_both_mapping_orders():
    a = StateStats(26 / 32, 25, 0, 0)
    b = StateStats(25 / 32, 24, 0, 0)
    assert select_state({"a": a, "b": b}) == "a"
    assert select_state({"b": b, "a": a}) == "a"


def test_exploration_exactly_cancels_negative_reward():
    states = {"a": StateStats(0, 25, 0, 0), "b": StateStats(1, 24, -7, -7)}
    assert select_state(states, c_puct=25) == "a"


def test_mean_selection_after_cancellation_of_large_product():
    state = StateStats(0.5)
    for _ in range(3):
        state = state.record(10_000_000_000_000_002)
    state = state.record(-30_000_000_000_000_008)
    assert state.mean_reward == -0.5
    states = {"a": state, "b": StateStats(0.5).record(-0.25)}
    assert select_state(states, c_puct=0, value="mean") == "b"


def test_mean_keeps_small_reward_across_updates():
    state = StateStats(0.5)
    for reward in (2**54, 1, -(2**54)):
        state = state.record(reward)
    assert state.mean_reward == Fraction(1, 3)
    states = {"a": state, "b": StateStats(0.5).record(0.25)}
    assert select_state(states, c_puct=0, value="mean") == "a"


def test_manual_statistics_initialize_running_total():
    state = StateStats(0.5, 2, 2**54, 2**53).record(-(2**54))
    assert state.mean_reward == 0
    assert state.record(1).mean_reward == 0.25


@pytest.mark.parametrize("reverse", [False, True])
def test_small_exploration_bonus_at_large_reward(reverse):
    items = [("a", StateStats(0, 1, 2**54, 2**54)),
             ("z", StateStats(1, 1, 2**54, 2**54))]
    if reverse:
        items.reverse()
    assert select_state(dict(items), c_puct=1) == "z"


@pytest.mark.parametrize("reverse", [False, True])
def test_mean_selection_distinguishes_means_that_round_to_the_same_float(reverse):
    first = StateStats(0.5).record(2**54)
    a = first.record(2**54)
    z = first.record(2**54 + 4)
    assert float(a.mean_reward) == float(z.mean_reward) == 2**54
    states = {"z": z, "a": a} if reverse else {"a": a, "z": z}
    assert select_state(states, c_puct=0, value="mean") == "z"


@pytest.mark.parametrize("reverse", [False, True])
def test_irrational_bonus_does_not_create_a_false_tie(reverse):
    a = StateStats(1).record(-12738103345051546)
    z = StateStats(0).record(0)
    states = {"z": z, "a": a} if reverse else {"a": a, "z": z}
    assert select_state(states, c_puct=2**54) == "z"


@pytest.mark.parametrize("value", ["max", "mean"])
def test_scores_above_float_range_remain_distinguishable(value):
    # Both bonuses are twice the largest float. A single reward unit decides.
    states = {"a": StateStats(1).record(0),
              "z": StateStats(1).record(1),
              "other": StateStats(0, 14, 0, 0)}
    assert select_state(states, c_puct=sys.float_info.max, value=value) == "z"


@pytest.mark.parametrize("lower", [2**54, float(2**54)])
def test_weights_distinguish_adjacent_large_rewards(lower):
    small = 1 / (1 + math.e)
    assert entropic_weights([lower, 2**54 + 1]) == pytest.approx([small, 1 - small])


@pytest.mark.parametrize("value", ["max", "mean"])
def test_selection_distinguishes_adjacent_large_rewards(value):
    a = StateStats(1).record(2**54)
    z = StateStats(1).record(2**54 + 1)
    assert select_state({"a": a, "z": z}, value=value) == "z"
    assert z.record(-(2**54)).mean_reward == 0.5


def test_rounded_mean_cannot_exceed_integer_maximum():
    reward = 2**54 + 3
    state = StateStats(1).record(reward).record(reward)
    assert state.mean_reward == state.max_reward == reward
    with pytest.raises(ValueError):
        StateStats(1, 1, reward, reward + 1)


@pytest.mark.parametrize("reward", [2**64 + 1024, -(2**64 + 3072)])
def test_repeated_integer_preserves_mean_and_uniform_weights(reward):
    first = StateStats(1).record(reward)
    second = first.record(reward)
    assert second.mean_reward == reward
    assert entropic_weights([first.mean_reward, second.mean_reward]) == [0.5, 0.5]


@pytest.mark.parametrize("midpoint", [2**54 + 2, -(2**54 + 2)])
def test_integer_midpoint_preserves_exact_mean_and_uniform_weights(midpoint):
    mixed = StateStats(1).record(midpoint - 1).record(midpoint + 1)
    repeated = StateStats(1).record(midpoint).record(midpoint)
    assert mixed.mean_reward == repeated.mean_reward == midpoint
    assert entropic_weights([mixed.mean_reward, repeated.mean_reward]) == [0.5, 0.5]


@pytest.mark.parametrize("first, second", [(1, 2), (2, 1)])
def test_mixed_integer_mean_and_weights_stay_between_observations(first, second):
    base = 2**54
    state = StateStats(1).record(base + first).record(base + second)
    assert state.mean_reward == base + Fraction(3, 2)
    weights = entropic_weights([base + 1, state.mean_reward, base + 2])
    expected = [math.exp(-0.5), 1, math.exp(0.5)]
    assert weights == pytest.approx([w / sum(expected) for w in expected])
    assert StateStats(1).record(state.mean_reward).mean_reward == state.mean_reward
    assert state.record(-2 * base).mean_reward == 1


@pytest.mark.parametrize("previous, reward", [(2, 3), (3, 2)])
def test_exact_mean_with_a_larger_past_maximum(previous, reward):
    base = 2**54
    state = StateStats(1, 2, base + 8, base + previous).record(base + reward)
    assert state.mean_reward == base + Fraction(2 * previous + reward, 3)
    assert state.max_reward == base + 8


@pytest.mark.parametrize("base", [10**400, Fraction(1, 3) - 10**400], ids=["integer", "fraction"])
def test_weights_beyond_float_range_preserve_unit_difference(base):
    assert entropic_weights([base, base + 1]) == entropic_weights([0, 1])


@pytest.mark.parametrize("reverse", [False, True])
def test_numpy_float_and_adjacent_large_integer_rewards(reverse):
    rewards = [np.float64(2**54), 2**54 + 1]
    if reverse:
        rewards.reverse()
    state = StateStats(1).record(rewards[0]).record(rewards[1])
    assert state.max_reward == 2**54 + 1
    assert state.mean_reward == Fraction(2**55 + 1, 2)


@pytest.mark.parametrize("reverse", [False, True])
def test_numpy_float_weights_with_adjacent_large_integer(reverse):
    rewards = [np.float64(2**54), 2**54 + 1]
    if reverse:
        rewards.reverse()
    assert entropic_weights(rewards, temperature=0.001) == (
        [1.0, 0.0] if reverse else [0.0, 1.0]
    )


def test_numpy_float_statistics_are_normalized_before_validation():
    lower = np.float64(2**54)
    with pytest.raises(ValueError):
        StateStats(1, 1, lower, 2**54 + 1)
    state = StateStats(np.float64(0.5), 1, lower, lower)
    assert type(state.prior) is float
    assert type(state.max_reward) is float
    assert type(state.mean_reward) is float


@pytest.mark.parametrize("base", [10**400, Fraction(1, 3) - 10**400], ids=["integer", "fraction"])
def test_selection_beyond_float_range_preserves_exact_rewards(base):
    first = StateStats(1).record(base)
    states = {"a": first.record(base), "z": first.record(base + 1)}
    assert states["z"].mean_reward == base + Fraction(1, 2)
    assert select_state(states, value="max") == "z"
    assert select_state(states, value="mean") == "z"


def test_numpy_fraction_repeated_update_matches_integer():
    reward = 2**62
    fraction = Fraction(np.int64(reward))
    assert StateStats(1).record(fraction).record(fraction) == (
        StateStats(1).record(reward).record(reward)
    )


@pytest.mark.parametrize("value", ["max", "mean"])
def test_numpy_fraction_selection_matches_integers(value):
    reward = 2**62 + 1
    fraction = Fraction(np.int64(reward))

    def choose(r):
        states = {"a": StateStats(0, 1, -r, -r), "z": StateStats(0, 1, r, r)}
        return select_state(states, value=value)

    assert choose(fraction) == choose(reward) == "z"


def test_numpy_fraction_weights_match_integers():
    reward = 2**62 + 1
    fraction = Fraction(np.int64(reward))
    assert entropic_weights([-fraction, fraction], temperature=2**62) == (
        entropic_weights([-reward, reward], temperature=2**62)
    )


def test_numpy_fraction_denominator_preserves_exact_mean():
    reward = Fraction(1, np.int64(2**62 + 1))
    state = StateStats(1).record(reward).record(0)
    assert state.mean_reward == Fraction(1, 2**63 + 2)
