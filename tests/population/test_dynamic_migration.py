import math

import pytest

from libreevolve.population.diversity_monitor import DiversityMetrics
from libreevolve.population.dynamic_migration import (
    rebalance_island_weights,
    recommend_migration,
)


def _diversity(novelty):
    return DiversityMetrics(
        cell_entropy=0.5,
        token_diversity=novelty,
        cell_churn=0.2,
        occupied_cells=2,
        pairs_compared=1,
    )


def test_stagnation_escalates_and_recovery_restores_ring_and_cadence():
    summaries = {"a": _diversity(0.02), "b": _diversity(0.03)}
    stagnant = {"a": [0.0, -0.01, 0.0], "b": [-0.01, 0.0, 0.0]}

    decision = recommend_migration(summaries, stagnant, stagnation_window=3)
    assert decision.topology == "star_hub"
    assert decision.hub_island_id == "b"
    assert decision.cadence_multiplier == 0.5
    assert decision.stagnant_islands == ("a", "b")

    recovered = recommend_migration(
        {"a": _diversity(0.02), "b": _diversity(0.8)},
        {"a": [0.0, 0.0, 0.0], "b": [0.0, 0.0, 0.1]},
        stagnation_window=3,
    )
    assert recovered.topology == "ring"
    assert recovered.cadence_multiplier == 1.0
    assert recovered.hub_island_id is None


def test_recommendation_uses_improving_island_as_hub_and_stable_ties():
    summaries = {"z": _diversity(0.05), "a": _diversity(0.05)}
    gains = {"z": [0.0, 0.0, 0.0], "a": [0.0, 0.0, 0.0]}
    first = recommend_migration(summaries, gains, stagnation_window=3)
    second = recommend_migration(dict(reversed(list(summaries.items()))), dict(reversed(list(gains.items()))), stagnation_window=3)
    assert first == second
    assert first.hub_island_id == "a"

    mixed = recommend_migration(
        {"stuck": _diversity(0.01), "frontier": _diversity(0.6)},
        {"stuck": [0.0, 0.0, 0.0], "frontier": [0.0, 0.0, 0.1]},
        stagnation_window=3,
    )
    assert mixed.topology == "ring"
    assert mixed.stagnant_islands == ("stuck",)


def test_single_island_does_not_recommend_migration():
    decision = recommend_migration(
        {"only": _diversity(0.0)}, {"only": [0.0, 0.0, 0.0]}, stagnation_window=3
    )
    assert decision.topology == "ring"
    assert decision.cadence_multiplier == 1.0
    assert decision.hub_island_id is None


def test_rebalance_reserves_floor_then_rewards_improvement_and_novelty():
    summaries = {"stuck": _diversity(0.0), "novel": _diversity(1.0), "fast": _diversity(0.0)}
    gains = {"stuck": [0.0], "novel": [0.0], "fast": [2.0]}
    weights = rebalance_island_weights(summaries, gains, min_island_share=0.2)
    assert sum(weights.values()) == pytest.approx(1.0)
    assert all(weight >= 0.2 for weight in weights.values())
    assert weights["fast"] > weights["novel"] > weights["stuck"]


def test_rebalance_equal_evidence_and_reordered_inputs_are_stable():
    summaries = {"c": _diversity(0.5), "a": _diversity(0.5), "b": _diversity(0.5)}
    gains = {key: [0.2, 0.1] for key in summaries}
    forward = rebalance_island_weights(summaries, gains, min_island_share=0.1)
    reverse = rebalance_island_weights(dict(reversed(list(summaries.items()))), dict(reversed(list(gains.items()))), min_island_share=0.1)
    assert forward == reverse == {"a": pytest.approx(1 / 3), "b": pytest.approx(1 / 3), "c": pytest.approx(1 / 3)}


def test_rebalance_single_island_gets_all_share():
    assert rebalance_island_weights({"only": _diversity(0.2)}, {"only": [0.0]}, min_island_share=1.0) == {"only": 1.0}


@pytest.mark.parametrize(
    "summaries,gains,floor",
    [
        ({"a": _diversity(0.1), "b": _diversity(0.1)}, {"a": [0.0], "b": [0.0]}, 0.6),
        ({"a": _diversity(0.1)}, {}, 0.1),
        ({"a": _diversity(0.1)}, {"a": [math.nan]}, 0.1),
        ({"a": _diversity(math.inf)}, {"a": [0.0]}, 0.1),
        ({"a": _diversity(0.1)}, {"a": [0.0]}, math.nan),
    ],
)
def test_rejects_invalid_inputs(summaries, gains, floor):
    with pytest.raises(ValueError):
        rebalance_island_weights(summaries, gains, min_island_share=floor)


def test_recommendation_rejects_missing_or_nonfinite_observations():
    with pytest.raises(ValueError, match="same island"):
        recommend_migration({"a": _diversity(0.0)}, {"b": [0.0]})
    with pytest.raises(ValueError, match="finite"):
        recommend_migration({"a": _diversity(0.0)}, {"a": [math.inf]})
