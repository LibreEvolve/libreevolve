"""Offline checks for the two-player Kuhn poker oracle."""
from fractions import Fraction
from itertools import permutations, product

import numpy as np
import pytest

from libreevolve.problems.benchmarks.imperfect_info_games import kuhn_poker as kuhn


CARDS = ("J", "Q", "K")
HISTORIES = (("", "cb"), ("c", "b"))
ACTIONS = {"": ("c", "b"), "c": ("c", "b"),
           "b": ("f", "c"), "cb": ("f", "c")}


def strategy(player, first_probability):
    return {(card, history): {actions[0]: first_probability(card, history),
                               actions[1]: 1 - first_probability(card, history)}
            for card in CARDS for history in HISTORIES[player]
            for actions in (ACTIONS[history],)}


def equilibrium():
    p0 = {"J": Fraction(1, 3), "Q": 0, "K": 1}
    p0_call = {"J": 0, "Q": Fraction(2, 3), "K": 1}
    p1 = {"J": Fraction(1, 3), "Q": 0, "K": 1}
    p1_call = {"J": 0, "Q": Fraction(1, 3), "K": 1}
    return (strategy(0, lambda c, h: 1 - p0[c] if h == "" else 1 - p0_call[c]),
            strategy(1, lambda c, h: 1 - p1[c] if h == "c" else 1 - p1_call[c]))


def independent_value(profile):
    def play(cards, h):
        winner = 1 if cards[0] > cards[1] else -1
        if h == "cc":
            return winner
        if h in ("bc", "cbc"):
            return 2 * winner
        if h == "bf":
            return 1
        if h == "cbf":
            return -1
        player = 0 if h in ("", "cb") else 1
        return sum(float(prob) * play(cards, h + action)
                   for action, prob in profile[player][(CARDS[cards[player]], h)].items())
    return sum(play(cards, "") for cards in permutations(range(3), 2)) / 6


def exhaustive_response(profile, player):
    keys = [(card, history) for card in CARDS for history in HISTORIES[player]]
    values = []
    for choices in product((0, 1), repeat=len(keys)):
        pure = {key: {a: int(i == choice) for i, a in enumerate(ACTIONS[key[1]])}
                for key, choice in zip(keys, choices)}
        candidate = list(profile)
        candidate[player] = pure
        values.append(independent_value(candidate) * (1 if player == 0 else -1))
    return max(values)


def test_rational_equilibrium_and_zero_sum():
    profile = equilibrium()
    result = kuhn.score(*profile)
    assert result.payoffs == pytest.approx((-1 / 18, 1 / 18))
    assert result.best_response_values == pytest.approx(result.payoffs)
    assert result.nash_conv == pytest.approx(0, abs=1e-12)
    assert result.exploitability == pytest.approx(result.nash_conv / 2)


def test_deterministic_profile_and_exhaustive_best_responses():
    profiles = [(strategy(0, lambda c, h: 1), strategy(1, lambda c, h: 1)),
                (strategy(0, lambda c, h: Fraction(CARDS.index(c) + 1, 4)),
                 strategy(1, lambda c, h: Fraction(1 if h == "c" else 2, 3)))]
    for profile in profiles:
        result = kuhn.score(*profile)
        assert result.payoffs[0] == pytest.approx(independent_value(profile))
        assert sum(result.payoffs) == pytest.approx(0)
        assert result.best_response_values == pytest.approx(
            tuple(exhaustive_response(profile, p) for p in (0, 1)))
        assert result.nash_conv == pytest.approx(sum(result.best_response_values))
    assert kuhn.score(*profiles[0]).nash_conv > 0


def test_deals_and_legal_histories():
    assert set(kuhn.DEALS) == set(permutations(CARDS, 2))
    assert set(kuhn.TERMINAL_HISTORIES) == {"cc", "bc", "bf", "cbc", "cbf"}


def test_float16_rounding_cannot_hide_excess_probability():
    player0, player1 = equilibrium()
    player0[("J", "")] = {"c": np.float16(0.5), "b": np.float16(0.50048828125)}
    with pytest.raises(ValueError, match="probabilities must sum to one"):
        kuhn.score(player0, player1)


@pytest.mark.parametrize("mutation", ["missing_info", "missing_action", "extra_info", "extra_action",
                                      "negative", "over_one", "huge", "not_normalized", "nan", "inf", "string"])
@pytest.mark.parametrize("player", [0, 1])
def test_invalid_strategies_rejected(mutation, player):
    profile = list(equilibrium())
    s = profile[player]
    key = next(iter(s))
    dist = s[key]
    action = next(iter(dist))
    if mutation == "missing_info":
        del s[key]
    elif mutation == "extra_info":
        s[("J", "invalid")] = {"c": 1, "b": 0}
    elif mutation == "missing_action":
        del dist[action]
    elif mutation == "extra_action":
        dist["invalid"] = 0
    else:
        dist[action] = {"negative": -0.1, "over_one": 1.1, "huge": 10**400, "not_normalized": 0.42,
                        "nan": float("nan"), "inf": float("inf"), "string": "1"}[mutation]
    with pytest.raises(ValueError):
        kuhn.score(*profile)
