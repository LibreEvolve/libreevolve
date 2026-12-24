"""Observable parent/inspiration sampling decisions (offline, no LLM calls)."""

from __future__ import annotations

from fractions import Fraction
import random

import pytest

from libreevolve.core.config import Config
from libreevolve.core.database import (
    SAMPLING_DECISION_JOURNAL_LIMIT,
    SAMPLING_DECISION_SCHEMA,
    ProgramDatabase,
    replay_sampling_decision,
)
from libreevolve.population.program import Program


def _objective_schema(metrics: tuple[str, ...] = ("score",)) -> dict:
    return {
        "metrics": [
            {
                "name": name,
                "direction": "maximize",
                "primary": index == 0,
                "bounds": [0.0, 1.0],
            }
            for index, name in enumerate(metrics)
        ],
        "primary_metric": metrics[0],
        "primary_bounds": [0.0, 1.0],
        "metric_count": len(metrics),
    }


def _db(tmp_path, seed: int = 7, metrics=("score",), **config) -> ProgramDatabase:
    config.setdefault("n_islands", 2)
    return ProgramDatabase(
        Config(log_dir=str(tmp_path / f"runs-{seed}"), problem_name="t", **config),
        objective_schema=_objective_schema(metrics),
        rng=random.Random(seed),
    )


def _program(index: int, fitness: float, **metadata) -> Program:
    return Program(
        id=f"cand-{index}",
        code="x=" + "1" * (index * 40 + 1),
        fitness=fitness,
        evaluation={"is_valid": True},
        metadata=dict(metadata),
    )


def _populate(db: ProgramDatabase, count: int = 5) -> list[Program]:
    programs = [_program(i, 0.1 + 0.15 * i) for i in range(count)]
    for program in programs:
        db.admit(program)
    return programs


def _rng_copy(db: ProgramDatabase) -> random.Random:
    clone = random.Random()
    clone.setstate(db._islands._rng.getstate())
    return clone


def _exact(entry: dict) -> Fraction:
    return Fraction(entry["selection_probability_exact"])


def _assert_common_shape(decision: dict) -> None:
    assert decision["schema"] == SAMPLING_DECISION_SCHEMA
    assert decision["candidate_pool_size"] == len(decision["candidate_pool_ids"])
    assert [entry["program_id"] for entry in decision["candidates"]] == list(
        dict.fromkeys(decision["candidate_pool_ids"])
    )
    for entry in decision["candidates"]:
        assert entry["multiplicity"] == decision["candidate_pool_ids"].count(
            entry["program_id"]
        )
        assert entry["selection_probability"] == float(_exact(entry))
        assert entry["selected"] is (
            entry["program_id"] in decision["selected_program_ids"]
        )
    assert decision["rng"]["seed"] == 42
    assert decision["rng"]["consumed"] is bool(decision["rng"]["draws"])


def test_explore_records_uniform_choice_with_migration_multiplicity(tmp_path):
    db = _db(tmp_path, migration_interval=1, migration_ratio=1.0)
    programs = _populate(db)
    assert db.maybe_migrate(1)
    replay_rng = _rng_copy(db)

    parent = db.sample("explore")
    decision = db.last_sampling_decision()

    _assert_common_shape(decision)
    assert decision["decision_kind"] == "parent"
    assert decision["strategy"] == "explore"
    assert decision["probability_model"] == "uniform_choice_with_multiplicity"
    assert decision["probability_kind"] == "selection"
    # Migration places every candidate on both islands, so each appears twice.
    assert decision["candidate_pool_size"] == 2 * len(programs)
    assert {entry["program_id"] for entry in decision["candidates"]} == {
        program.id for program in programs
    }
    assert all(entry["multiplicity"] == 2 for entry in decision["candidates"])
    assert all(_exact(entry) == Fraction(1, 5) for entry in decision["candidates"])
    assert sum(_exact(entry) for entry in decision["candidates"]) == 1
    assert decision["selected_program_ids"] == [parent.id]
    assert Fraction(decision["selected_probability_exact"]) == Fraction(1, 5)
    assert decision["rng"]["draws"] == [
        {"method": "random.choice", "population_size": 10}
    ]
    assert replay_sampling_decision(decision, replay_rng) == [parent.id]
    assert replay_rng.getstate() == db._islands._rng.getstate()


def test_exploit_is_deterministic_and_does_not_consume_rng(tmp_path):
    db = _db(tmp_path)
    programs = _populate(db)
    state = db._islands._rng.getstate()

    parent = db.sample("exploit")
    decision = db.last_sampling_decision()

    _assert_common_shape(decision)
    assert parent.id == programs[-1].id
    assert decision["probability_model"] == "deterministic"
    assert decision["rng"]["consumed"] is False
    assert decision["rng"]["state_sha256_before"] == decision["rng"]["state_sha256_after"]
    assert db._islands._rng.getstate() == state
    # The exploit pool is one best per island.
    assert decision["candidate_pool_size"] == 2
    probabilities = {entry["program_id"]: _exact(entry) for entry in decision["candidates"]}
    assert probabilities[parent.id] == 1
    assert sum(probabilities.values()) == 1
    assert decision["policy_metadata"] == db.last_sample_metadata()


def test_metric_niche_records_target_and_cursor(tmp_path):
    db = _db(tmp_path, metrics=("primary", "latency"))
    latency = _program(
        0,
        0.1,
        selection_score=0.1,
        normalized_metrics={"primary": 0.1, "latency": 0.95},
    )
    primary = _program(
        1,
        0.9,
        selection_score=0.9,
        normalized_metrics={"primary": 0.9, "latency": 0.1},
    )
    db.admit(latency)
    db.admit(primary)

    first = db.sample("metric")
    first_decision = db.last_sampling_decision()
    second = db.sample("metric")
    second_decision = db.last_sampling_decision()

    assert (first.id, second.id) == (primary.id, latency.id)
    assert first_decision["policy_metadata"]["target_metric"] == "primary"
    assert second_decision["policy_metadata"]["target_metric"] == "latency"
    assert first_decision["cursor_state"]["metric_sample_index"] == 0
    assert second_decision["cursor_state"]["metric_sample_index"] == 1
    for decision, selected in ((first_decision, primary), (second_decision, latency)):
        _assert_common_shape(decision)
        assert decision["probability_model"] == "deterministic"
        assert set(decision["candidate_pool_ids"]) == {primary.id, latency.id}
        assert {
            entry["program_id"]: _exact(entry) for entry in decision["candidates"]
        } == {selected.id: 1, ({primary.id, latency.id} - {selected.id}).pop(): 0}


def test_metric_fallback_to_exploit_uses_exploit_pool(tmp_path):
    db = _db(tmp_path)
    programs = _populate(db, count=3)

    parent = db.sample("metric")
    decision = db.last_sampling_decision()

    assert decision["strategy"] == "metric"
    assert decision["effective_strategy"] == "exploit"
    assert decision["policy_metadata"]["fallback_strategy"] == "exploit"
    assert parent.id == programs[-1].id
    assert decision["candidate_pool_size"] == 2


def test_novelty_records_descriptor_ranking(tmp_path):
    db = _db(tmp_path)
    _populate(db, count=4)

    parent = db.sample("novelty")
    decision = db.last_sampling_decision()

    _assert_common_shape(decision)
    assert decision["probability_model"] == "deterministic"
    descriptors = {
        entry["program_id"]: entry["novelty_descriptor"]
        for entry in decision["candidates"]
    }
    assert len(descriptors) == 4
    assert descriptors[parent.id] == max(descriptors.values())
    assert {
        entry["program_id"]
        for entry in decision["candidates"]
        if _exact(entry) == 1
    } == {parent.id}


def test_random_inspirations_record_exact_inclusion_and_outcome(tmp_path):
    db = _db(tmp_path)
    programs = _populate(db)
    excluded = programs[0].id
    replay_rng = _rng_copy(db)

    chosen = db.sample_diverse(3, exclude_ids={excluded}, strategy="random")
    decision = db.last_sampling_decision()

    _assert_common_shape(decision)
    assert decision["decision_kind"] == "inspiration"
    assert decision["probability_kind"] == "inclusion"
    assert decision["probability_model"] == "uniform_sample_without_replacement"
    assert decision["excluded_program_ids"] == [excluded]
    assert decision["requested_count"] == 3
    assert excluded not in decision["candidate_pool_ids"]
    assert decision["candidate_pool_size"] == 4
    assert all(_exact(entry) == Fraction(3, 4) for entry in decision["candidates"])
    # Expected inclusion count equals the sample size.
    assert sum(_exact(entry) for entry in decision["candidates"]) == 3
    assert Fraction(decision["selected_probability_exact"]) == Fraction(1, 4 * 3 * 2)
    assert decision["selected_program_ids"] == [program.id for program in chosen]
    assert replay_sampling_decision(decision, replay_rng) == [
        program.id for program in chosen
    ]


def test_mixed_inspirations_record_ignored_draw_and_replay(tmp_path):
    db = _db(tmp_path)
    _populate(db)
    replay_rng = _rng_copy(db)

    chosen = db.sample_diverse(2, strategy="mixed")
    decision = db.last_sampling_decision()

    _assert_common_shape(decision)
    assert decision["probability_model"] == "deterministic_with_ignored_draw"
    assert decision["rng"]["consumed"] is True
    assert decision["rng"]["draws"][0]["affects_selection"] is False
    assert Fraction(decision["selected_probability_exact"]) == 1
    assert sorted(
        entry["program_id"] for entry in decision["candidates"] if _exact(entry) == 1
    ) == sorted(program.id for program in chosen)
    assert replay_sampling_decision(decision, replay_rng) == [
        program.id for program in chosen
    ]


@pytest.mark.parametrize(
    "strategy", ["selection", "metric", "frontier", "lineage", "novelty", "recency"]
)
def test_deterministic_inspiration_strategies_record_unit_inclusion(tmp_path, strategy):
    db = _db(tmp_path)
    _populate(db)

    chosen = db.sample_diverse(2, strategy=strategy)
    decision = db.last_sampling_decision()

    _assert_common_shape(decision)
    assert decision["probability_model"] == "deterministic"
    assert decision["rng"]["consumed"] is False
    assert sum(_exact(entry) for entry in decision["candidates"]) == len(chosen)
    assert Fraction(decision["selected_probability_exact"]) == 1


def test_empty_archive_records_empty_decisions(tmp_path):
    db = _db(tmp_path)

    assert db.sample("explore") is None
    parent_decision = db.last_sampling_decision()
    assert db.sample_diverse(3, strategy="random") == []
    inspiration_decision = db.last_sampling_decision()

    for decision in (parent_decision, inspiration_decision):
        assert decision["candidate_pool_ids"] == []
        assert decision["selected_program_ids"] == []
        assert decision["rng"]["consumed"] is False
        assert decision["selected_probability_exact"] == "1/1"


def test_sample_mixed_records_exact_mixture_probability(tmp_path):
    db = _db(tmp_path)
    programs = _populate(db, count=4)
    best = programs[-1]
    replay_rng = _rng_copy(db)

    parent = db.sample_mixed(0.25)
    decision = db.last_sampling_decision()

    _assert_common_shape(decision)
    assert decision["strategy"] == "mixed"
    assert decision["probability_model"] == "explore_exploit_mixture"
    draw = decision["strategy_draw"]
    assert Fraction(draw["explore_probability_exact"]) == Fraction(1, 4)
    assert draw["chosen_strategy"] == ("explore" if draw["draw"] < 0.25 else "exploit")
    assert decision["effective_strategy"] == draw["chosen_strategy"]
    assert draw["exploit_program_id"] == best.id
    probabilities = {entry["program_id"]: _exact(entry) for entry in decision["candidates"]}
    assert probabilities[best.id] == Fraction(1, 4) * Fraction(1, 4) + Fraction(3, 4)
    for program in programs[:-1]:
        assert probabilities[program.id] == Fraction(1, 16)
    assert sum(probabilities.values()) == 1
    assert Fraction(decision["selected_probability_exact"]) == probabilities[parent.id]
    assert replay_sampling_decision(decision, replay_rng) == [parent.id]


@pytest.mark.parametrize("ratio", [-0.1, 1.5, float("nan"), True, "0.5"])
def test_sample_mixed_rejects_invalid_explore_ratio(tmp_path, ratio):
    db = _db(tmp_path)
    with pytest.raises(ValueError, match="explore_ratio"):
        db.sample_mixed(ratio)


def _decision_sequence(tmp_path, seed: int) -> list[dict]:
    db = _db(tmp_path, seed=seed)
    _populate(db)
    for _ in range(6):
        parent = db.sample_mixed(0.5)
        db.sample_diverse(2, exclude_ids={parent.id}, strategy="random")
    return db.sampling_decisions()


def test_seeded_decisions_are_deterministic_and_replay_in_sequence(tmp_path):
    first = _decision_sequence(tmp_path / "a", seed=11)
    second = _decision_sequence(tmp_path / "b", seed=11)
    other = _decision_sequence(tmp_path / "c", seed=12)

    assert first == second
    assert first[0]["rng"]["state_sha256_before"] != other[0]["rng"]["state_sha256_before"]
    assert [d["decision_sequence"] for d in first] == list(range(1, 13))

    # Reconstruct the RNG at the first decision and replay the whole chain.
    db = _db(tmp_path / "d", seed=11)
    _populate(db)
    replay_rng = _rng_copy(db)
    for decision in first:
        assert replay_sampling_decision(decision, replay_rng) == decision[
            "selected_program_ids"
        ]


def test_replay_rejects_wrong_rng_state_and_tampered_decision(tmp_path):
    db = _db(tmp_path)
    _populate(db)
    replay_rng = _rng_copy(db)
    db.sample("explore")
    decision = db.last_sampling_decision()

    with pytest.raises(ValueError, match="rng state"):
        replay_sampling_decision(decision, random.Random(0))

    tampered = dict(decision)
    tampered["selected_program_ids"] = ["not-the-selection"]
    with pytest.raises(ValueError, match="does not match recorded"):
        replay_sampling_decision(tampered, replay_rng)

    with pytest.raises(ValueError, match="recorded sampling decision"):
        replay_sampling_decision({"schema": "other"}, replay_rng)


def test_journal_is_bounded_and_returns_copies(tmp_path):
    db = _db(tmp_path)
    _populate(db, count=2)
    assert db.last_sampling_decision() is None
    for _ in range(SAMPLING_DECISION_JOURNAL_LIMIT + 3):
        db.sample("exploit")

    journal = db.sampling_decisions()
    assert len(journal) == SAMPLING_DECISION_JOURNAL_LIMIT
    assert journal[0]["decision_sequence"] == 4
    assert journal[-1] == db.last_sampling_decision()

    journal[-1]["candidates"].clear()
    db.last_sampling_decision()["candidate_pool_ids"].clear()
    assert db.last_sampling_decision()["candidates"]
    assert db.sampling_decisions()[-1]["candidate_pool_ids"]


def test_unknown_strategy_records_nothing(tmp_path):
    db = _db(tmp_path)
    _populate(db, count=2)
    with pytest.raises(ValueError, match="Unknown strategy"):
        db.sample("bogus")
    with pytest.raises(ValueError, match="Unknown inspiration strategy"):
        db.sample_diverse(1, strategy="bogus")
    assert db.sampling_decisions() == []
