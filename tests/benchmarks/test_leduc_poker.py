"""Offline fixtures for the exact two-player Leduc poker oracle."""
from collections import Counter
import pytest
from libreevolve.problems.benchmarks.imperfect_info_games import leduc_poker as leduc


def fold_profile():
    result = []
    for infosets in leduc.INFOSETS:
        strategy = {}
        for key, actions in infosets.items():
            facing = key[2].endswith(("b", "r"))
            action = "f" if facing and "f" in actions else ("c" if "c" in actions else actions[0])
            strategy[key] = {candidate: float(candidate == action) for candidate in actions}
        result.append(strategy)
    return tuple(result)


def test_physical_chance_deals_have_correct_multiplicity():
    assert len(leduc.DEALS) == 120
    counts = Counter(leduc.DEALS)
    assert counts[("J", "Q", "K")] == 8
    assert counts[("J", "J", "Q")] == 4
    assert counts[("J", "J", "J")] == 0
    assert sum(counts.values()) == 120


def test_terminal_rank_and_tie_fixture():
    assert leduc.terminal_payoffs(("J", "Q"), "J", (1, 1)) == (1.0, -1.0)
    assert leduc.terminal_payoffs(("Q", "J"), "J", (1, 1)) == (-1.0, 1.0)
    assert leduc.terminal_payoffs(("Q", "Q"), "J", (1, 1)) == (0.0, 0.0)


def test_deterministic_fold_profile_best_responses_and_repeatability():
    p0, p1 = fold_profile()
    score = leduc.score(p0, p1)
    assert score == leduc.score(p0, p1)
    assert score.payoffs == pytest.approx((0.0, 0.0))
    assert score.best_response_values == pytest.approx((1.0, 1.0))
    assert score.nash_conv == pytest.approx(2.0)
    assert score.exploitability == pytest.approx(1.0)
    assert sum(score.payoffs) == pytest.approx(0.0)


@pytest.mark.parametrize("player", [0, 1])
@pytest.mark.parametrize("mutation", ["missing_info", "missing_action", "negative", "nan", "inf",
                                      "huge", "over_one", "not_normalized"])
def test_invalid_complete_strategy_distributions_are_rejected(player, mutation):
    strategies = list(fold_profile())
    strategy = strategies[player]
    key = next(iter(strategy))
    action = leduc.INFOSETS[player][key][0]
    if mutation == "missing_info":
        del strategy[key]
    elif mutation == "missing_action":
        del strategy[key][action]
    elif mutation == "negative":
        strategy[key][action] = -0.1
    elif mutation == "nan":
        strategy[key][action] = float("nan")
    elif mutation == "inf":
        strategy[key][action] = float("inf")
    elif mutation == "huge":
        strategy[key][action] = 10**400
    elif mutation == "over_one":
        strategy[key][action] = 1.1
    else:
        strategy[key][action] = 0.25
    with pytest.raises(ValueError):
        leduc.score(*strategies)
