import math
from dataclasses import asdict
import random

import pytest

from libreevolve.population.diversity_monitor import (
    DiversityMonitor,
    DiversityObservation,
    _rescue_cell,
    measure_diversity,
)


def test_occupancy_frequencies_and_churn():
    first = measure_diversity([(0,), (0,), (0,), (1,)], ["a", "b"])
    expected = -(0.75 * math.log(0.75) + 0.25 * math.log(0.25)) / math.log(2)
    assert first.cell_entropy == pytest.approx(expected)
    assert first.token_diversity == 1
    assert first.cell_churn is None
    second = measure_diversity([(1,), (2,)], ["a", "b"], previous_cells=[(0,), (1,)])
    assert second.cell_churn == pytest.approx(2 / 3)
    assert measure_diversity([], [], previous_cells=[]).cell_churn == 0


def test_empty_singleton_and_empty_tokens():
    assert measure_diversity([], []).cell_entropy == 0
    assert measure_diversity([], []).token_diversity is None
    assert measure_diversity([(0,)], ["a"]).token_diversity is None
    assert measure_diversity([(0,), (1,)], ["", ""]).token_diversity == 0


def test_convergence_recovery_and_finite_rescue():
    monitor = DiversityMonitor(threshold=0.2, rescue_interval=2)
    cells = [(0,), (1,)]
    assert not monitor.observe(cells, ["alpha", "beta"]).rescue_active
    entry = monitor.observe(cells, ["alpha", "alpha"])
    assert entry.warning == "mode_collapse_warning"
    assert entry.rescue_active
    assert monitor.observe(cells, ["alpha", "alpha"]).rescue_active
    expired = monitor.observe(cells, ["alpha", "alpha"])
    assert not expired.rescue_active and expired.warning is None
    assert not monitor.observe(cells, ["alpha", "beta"]).rescue_active
    assert monitor.observe(cells, ["alpha", "alpha"]).warning == "mode_collapse_warning"
    assert not monitor.observe(cells, ["alpha", "beta"]).rescue_active


@pytest.mark.parametrize("boundary", [
    ["a b c d e f g h i", "a b c d e f g h i j"],
    # Pair distances of 0, 3/20 and 3/20 average to exactly 1/10.
    [
        "a b c d e f g h i j k l m n o p q",
        "q p o n m l k j i h g f e d c b a",
        "a b c d e f g h i j k l m n o p q r s t",
    ],
], ids=["single-pair", "three-pairs"])
def test_default_threshold_boundary_does_not_collapse_and_rearms(boundary):
    monitor = DiversityMonitor()
    cells = [(0,), (1,)]

    fresh = monitor.observe(cells, boundary)
    assert fresh.metrics.token_diversity == 0.1
    assert fresh.warning is None and not fresh.rescue_active

    assert monitor.observe(cells, ["a", "a"]).warning == "mode_collapse_warning"
    recovered = monitor.observe(cells, boundary)
    assert recovered.warning is None and not recovered.rescue_active
    assert monitor.observe(cells, ["a", "a"]).warning == "mode_collapse_warning"


def test_insufficient_data_does_not_trigger():
    monitor = DiversityMonitor(threshold=0.2, rescue_interval=2)
    for cells, texts in [([], []), ([(0,)], ["a"])]:
        result = monitor.observe(cells, texts)
        assert not result.rescue_active and result.warning is None


def test_bounded_pairs_replay_and_no_code_in_diagnostics():
    cells = [(0,), (1,), (2,)]
    texts = ["private_alpha", "private_beta", "private_gamma", "private_delta"]
    sequences = []
    for _ in range(2):
        monitor = DiversityMonitor(threshold=0.5, rescue_interval=2, max_pairs=2)
        sequences.append([asdict(monitor.observe(cells, texts)) for _ in range(3)])
    assert sequences[0] == sequences[1]
    assert sequences[0][0]["metrics"]["pairs_compared"] == 2
    assert "private_" not in repr(sequences)


@pytest.mark.parametrize("kwargs", [
    {"threshold": -0.1}, {"threshold": float("nan")}, {"threshold": 1.1},
    {"rescue_interval": 0}, {"rescue_interval": True}, {"max_pairs": 0},
])
def test_invalid_configuration(kwargs):
    with pytest.raises(ValueError):
        DiversityMonitor(**kwargs)


def test_pair_selection_and_token_overlap():
    metrics = measure_diversity([(0,)], ["a b", "a c", "z"], max_pairs=1)
    assert metrics.token_diversity == pytest.approx(2 / 3)
    assert metrics.pairs_compared == 1


def test_invalid_observation_does_not_change_monitor_state():
    monitor = DiversityMonitor(threshold=0.5, rescue_interval=2)
    monitor.observe([(0,)], ["same", "same"])
    with pytest.raises(ValueError):
        monitor.observe([(1,)], ["text", None])
    result = monitor.observe([(0,)], ["same", "same"])
    assert result.rescue_active and result.warning is None
    assert result.metrics.cell_churn == 0


def test_missing_data_stops_rescue_without_rearming():
    monitor = DiversityMonitor(threshold=0.5, rescue_interval=3)
    assert monitor.observe([(0,)], ["a", "a"]).warning
    assert not monitor.observe([], []).rescue_active
    assert monitor.observe([(0,)], ["a", "a"]).warning is None
    monitor.observe([(0,)], ["a", "b"])
    assert monitor.observe([(0,)], ["a", "a"]).warning


def test_rescue_sampling_prefers_least_visited_during_finite_collapse():
    monitor = DiversityMonitor(threshold=0.2, rescue_interval=2)
    cells = [(0,), (1,), (2,)]
    counts = {(0,): 8, (1,): 0, (2,): 3}
    rng = random.Random(17)

    assert not monitor.observe(cells, ["alpha", "beta"]).rescue_active
    first = monitor.observe(cells, ["alpha", "alpha"])
    second = monitor.observe(cells, ["alpha", "alpha"])
    third = monitor.observe(cells, ["alpha", "alpha"])
    assert first.warning == "mode_collapse_warning"
    assert _rescue_cell(first, counts, rng) == (1,)
    assert _rescue_cell(second, counts, rng) == (1,)
    assert counts == {(0,): 8, (1,): 0, (2,): 3}
    assert not third.rescue_active
    assert _rescue_cell(third, counts, rng) is None


def test_rescue_sampling_stops_immediately_on_recovery():
    monitor = DiversityMonitor(threshold=0.2, rescue_interval=3)
    cells = [(0,), (1,)]
    monitor.observe(cells, ["alpha", "beta"])
    assert monitor.observe(cells, ["alpha", "alpha"]).rescue_active
    recovered = monitor.observe(cells, ["alpha", "beta"])
    assert not recovered.rescue_active
    assert _rescue_cell(recovered, {(0,): 0, (1,): 1}, random.Random(1)) is None


def test_rescue_ties_are_order_independent_and_inactive_preserves_rng():
    active = DiversityObservation(measure_diversity([], []), True, None)
    counts = {(2,): 0, (0,): 0, (1,): 4}
    reverse_counts = dict(reversed(list(counts.items())))
    left_rng = random.Random(41)
    right_rng = random.Random(41)
    assert [
        _rescue_cell(active, counts, left_rng) for _ in range(8)
    ] == [
        _rescue_cell(active, reverse_counts, right_rng) for _ in range(8)
    ]

    inactive_rng = random.Random(29)
    state = inactive_rng.getstate()
    inactive = DiversityObservation(measure_diversity([], []), False, None)
    assert _rescue_cell(inactive, counts, inactive_rng) is None
    assert inactive_rng.getstate() == state


@pytest.mark.parametrize("counts", [
    {(True,): 0}, {(0, False): 0}, {(0,): -1}, {(0,): True}, {(0,): 1.5},
])
def test_rescue_sampling_validates_inputs_before_drawing(counts):
    observation = DiversityObservation(measure_diversity([], []), True, None)
    rng = random.Random(31)
    state = rng.getstate()
    with pytest.raises(ValueError):
        _rescue_cell(observation, counts, rng)
    assert rng.getstate() == state


def test_rescue_sampling_empty_mapping_returns_none_without_drawing():
    observation = DiversityObservation(measure_diversity([], []), True, None)
    rng = random.Random(37)
    state = rng.getstate()
    assert _rescue_cell(observation, {}, rng) is None
    assert rng.getstate() == state
