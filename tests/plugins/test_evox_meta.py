import copy
import json
import sys

import pytest

from libreevolve.plugins.evox_meta import advise, _replay_advice


def settings(**overrides):
    return {"explore_ratio": 0.3, "num_inspirations": 3,
            "inspiration_strategy": "mixed", "migration_interval": 25,
            "model_weights": [0.7, 0.3], **overrides}


def observations(scores=(1.0, 1.0, 1.0), occupancy=(2, 2, 2, 2)):
    return [{"generation": i, "best_fitness": score, "occupancy": list(occupancy)}
            for i, score in enumerate(scores)]


def test_improving_archive_and_rolling_window():
    result = advise(observations((0, 1, 2, 4)), settings(), window=3)
    assert result["evidence"]["velocity"] == 1.5
    assert result["evidence"]["entropy"] == pytest.approx(1)
    assert result["changes"] == []


@pytest.mark.parametrize("baseline", [2**53, float(2**53)])
def test_large_integer_fitness_gain_is_not_lost(baseline):
    result = advise(observations((baseline, 2**53 + 1), (1, 1)), settings())
    evidence = result["evidence"]
    assert evidence["baseline_fitness"] == baseline
    assert evidence["window_best_fitness"] == 2**53 + 1
    assert evidence["velocity"] == 1
    assert not evidence["stalled"]
    assert result["changes"] == []


def test_positive_gain_with_underflowing_velocity_is_not_stalled():
    data = observations((0, 1), (1, 1))
    data[1]["generation"] = 10**400
    result = advise(data, settings())
    saved = json.loads(json.dumps(result, allow_nan=False))
    assert saved["evidence"]["last_generation"] == 10**400
    assert not result["evidence"]["stalled"]
    assert result["changes"] == []


@pytest.mark.parametrize("limit", [sys.int_info.str_digits_check_threshold,
                                   sys.int_info.default_max_str_digits])
@pytest.mark.parametrize("field", ["generation", "window", "migration_interval"])
def test_advice_rejects_integers_beyond_json_limit(field, limit):
    oversized = 10**limit
    data = observations((1,))
    config = settings()
    window = 5
    if field == "generation":
        data[0]["generation"] = oversized
    elif field == "window":
        window = oversized
    else:
        data = observations()  # A stall includes the old interval in the proposal.
        config["migration_interval"] = oversized

    previous_limit = sys.get_int_max_str_digits()
    try:
        sys.set_int_max_str_digits(limit)
        with pytest.raises(ValueError):
            advise(data, config, window=window)
    finally:
        sys.set_int_max_str_digits(previous_limit)


def test_stalled_archive_proposes_and_records_changes_without_mutation():
    data, config = observations(), settings()
    before = copy.deepcopy((data, config))
    result = advise(data, config)
    assert (data, config) == before
    assert {c["field"] for c in result["changes"]} == {
        "explore_ratio", "num_inspirations", "migration_interval", "model_weights"}
    assert all(c["reason"] and c["old"] != c["new"] for c in result["changes"])
    assert result["evidence"]["velocity"] == 0
    assert json.dumps(result, allow_nan=False, sort_keys=True) == json.dumps(
        advise(data, config), allow_nan=False, sort_keys=True)


def test_single_cell_collapses_even_when_improving():
    result = advise(observations((1, 2, 3), (0, 4, 0, 0)), settings())
    assert result["evidence"]["entropy"] == 0
    assert any(c["field"] == "inspiration_strategy" and c["new"] == "metric_diverse"
               for c in result["changes"])


def test_empty_archive_and_insufficient_history_are_not_collapse_or_stall():
    result = advise(observations((1,), (0, 0)), settings())
    assert result["evidence"]["entropy"] is None
    assert result["evidence"]["velocity"] is None
    assert result["changes"] == []
    assert advise([], settings())["changes"] == []


def test_bounds_and_disabled_migration():
    result = advise(observations(), settings(explore_ratio=0.98, num_inspirations=10,
                    migration_interval=0, model_weights=[0.02, 0.98]))
    changes = {c["field"]: c["new"] for c in result["changes"]}
    assert changes == {"explore_ratio": 1.0}
    result = advise(observations(), settings(migration_interval=1))
    assert not any(c["field"] == "migration_interval" for c in result["changes"])


@pytest.mark.parametrize("alter", [
    lambda o: o[0].update(best_fitness=float("nan")),
    lambda o: o[0].update(best_fitness=True),
    lambda o: o[0].update(occupancy=[-1, 1]),
    lambda o: o[0].update(occupancy=[float("inf")]),
    lambda o: o[1].update(generation=0),
])
def test_invalid_observations_fail_without_mutation(alter):
    data, config = observations(), settings()
    alter(data)
    before = copy.deepcopy((data, config))
    with pytest.raises(ValueError):
        advise(data, config)
    assert repr((data, config)) == repr(before)


@pytest.mark.parametrize("overrides", [
    {"explore_ratio": 1.1}, {"num_inspirations": -1},
    {"migration_interval": True}, {"model_weights": [1, 0]},
    {"model_weights": [float("nan"), 1]}, {"inspiration_strategy": "bad"},
])
def test_invalid_settings_are_rejected(overrides):
    with pytest.raises(ValueError):
        advise(observations(), settings(**overrides))


def test_empty_archive_with_stall_uses_velocity_only():
    result = advise(observations(occupancy=()), settings())
    assert result["evidence"]["entropy"] is None
    assert result["evidence"]["stalled"]
    assert not result["evidence"]["collapsed"]
    assert all(c["field"] != "inspiration_strategy" for c in result["changes"])


def test_entropy_counts_all_cells_and_extreme_finite_counts():
    result = advise(observations((1, 2), (1, 1, 0, 0)), settings())
    assert result["evidence"]["entropy"] == pytest.approx(0.5)
    result = advise(observations((1, 2), (1, 10**308)), settings())
    assert 0 <= result["evidence"]["entropy"] <= 1


def test_uniform_occupancy_entropy_stays_within_bounds():
    result = advise(observations((1, 1), [1, 1, 1, 1, 1]), settings())
    entropy = result["evidence"]["entropy"]
    assert 0 <= entropy <= 1
    assert entropy == pytest.approx(1)


def test_large_archive_at_collapse_threshold_is_order_independent():
    # Half the mass is in one cell, giving entropy log(400000) / 2.
    counts = [100_000] + [1] * 100_000 + [0] * 299_999
    forward = advise(observations((1, 2), counts), settings())
    counts.reverse()
    backward = advise(observations((1, 2), counts), settings())

    assert forward == backward
    assert forward["evidence"]["entropy"] == pytest.approx(0.5, abs=1e-12)
    assert not forward["evidence"]["collapsed"]
    assert forward["changes"] == []


def test_entropy_collapse_threshold_with_rounding():
    boundary = advise(observations((1, 2), (1, 1, 1, 0, 0, 0, 0, 0, 0)), settings())
    assert boundary["evidence"]["entropy"] == pytest.approx(0.5)
    assert not boundary["evidence"]["collapsed"]
    assert boundary["changes"] == []

    lower = advise(observations((1, 2), (1, 1, 0, 0, 0, 0, 0, 0, 0)), settings())
    assert lower["evidence"]["collapsed"]
    assert len(lower["changes"]) == 5


@pytest.mark.parametrize("window", [1, 0, True, 2.5])
def test_invalid_window(window):
    with pytest.raises(ValueError):
        advise(observations(), settings(), window=window)


def test_invalid_velocity_is_rejected():
    with pytest.raises(ValueError, match="velocity"):
        advise(observations((-1e308, 1e308)), settings())


def test_replay_emits_chronological_proposals_with_window_evidence():
    data = observations((1, 1, 2, 2))
    config = settings()
    before = copy.deepcopy((data, config))

    events = _replay_advice(data, config, window=2)

    assert [event["generation"] for event in events] == [1, 1, 1, 1, 3, 3, 3, 3]
    assert [event["field"] for event in events[:4]] == [
        "explore_ratio", "num_inspirations", "migration_interval", "model_weights"]
    inspiration = [event for event in events if event["field"] == "num_inspirations"]
    assert [(event["old"], event["new"]) for event in inspiration] == [(3, 4), (4, 5)]
    migration = [event for event in events if event["field"] == "migration_interval"]
    assert [(event["old"], event["new"]) for event in migration] == [(25, 24), (24, 23)]
    assert all(event["type"] == "proposed_policy_change" for event in events)
    assert all(event["reason"] and event["evidence"]["first_generation"] == event["generation"] - 1
               and event["evidence"]["last_generation"] == event["generation"] for event in events)
    assert [event["evidence"]["window_best_fitness"] for event in events] == [1] * 4 + [2] * 4
    assert json.loads(json.dumps(events, allow_nan=False)) == events
    assert (data, config) == before


def test_replay_snapshots_each_field_when_stall_and_collapse_coincide():
    data = observations((1, 1))
    data[1]["occupancy"] = [0, 8, 0, 0]
    config = settings()

    events = _replay_advice(data, config)
    by_field = {event["field"]: event for event in events}
    assert len(events) == len(by_field) == 5
    assert {field: event["old"] for field, event in by_field.items()} == config
    assert by_field["inspiration_strategy"]["new"] == "metric_diverse"
    assert by_field["model_weights"]["new"] == pytest.approx([0.6, 0.4])
    for event in events:
        assert event["generation"] == 1
        assert event["reason"] == "stalled fitness and collapsed occupancy"
        assert event["evidence"]["velocity"] == event["evidence"]["entropy"] == 0

    # Preparing one field for display must not alter another field's provenance.
    by_field["inspiration_strategy"]["evidence"].pop("entropy")
    assert by_field["explore_ratio"]["evidence"]["entropy"] == 0


def test_replay_disabled_migration_and_no_events_at_improving_boundaries():
    events = _replay_advice(observations((1, 1, 2, 2)), settings(migration_interval=0), window=2)

    assert [event["generation"] for event in events] == [1, 1, 1, 3, 3, 3]
    assert all(event["field"] != "migration_interval" for event in events)


@pytest.mark.parametrize("generations", [(0, 2, 1, 3), (0, 1, 1, 3), (1, 2, 3, 3)])
def test_replay_rejects_invalid_ordering_across_boundaries(generations):
    data = observations((1, 1, 2, 2))
    for record, generation in zip(data, generations):
        record["generation"] = generation
    before = copy.deepcopy(data)

    with pytest.raises(ValueError, match="increasing"):
        _replay_advice(data, settings(), window=2)

    assert data == before
