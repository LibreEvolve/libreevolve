"""Seeded island migration policies, lineage records and replay (offline)."""
from __future__ import annotations

import copy
import random

import pytest

from libreevolve.core.config import Config
from libreevolve.population.islands import (
    ISLAND_MIGRATION_DECISION_SCHEMA,
    ISLAND_MIGRATION_LINEAGE_SCHEMA,
    IslandModel,
    MigrationPolicy,
    replay_migration_decision,
)
from libreevolve.population.program import Program

POLICIES = [
    MigrationPolicy(),
    MigrationPolicy(topology="seeded_random_target", seed=7),
    MigrationPolicy(selection="seeded_random_elites", seed=11),
    MigrationPolicy(
        topology="seeded_random_target", selection="seeded_random_elites", seed=3
    ),
]


def _program(index: int, island: int, *, parent: Program | None = None) -> Program:
    lineage = [] if parent is None else [*parent.lineage, parent.id]
    return Program(
        id=f"prog-{island}-{index}",
        code=f"def solve():\n    return {island * 100 + index}\n" + "x = 1\n" * index,
        fitness=0.1 + 0.05 * index + 0.01 * island,
        generation=index,
        parent_id=None if parent is None else parent.id,
        lineage=lineage,
        evaluation={"is_valid": True},
    )


def _populated_model(n_islands: int = 4, per_island: int = 4) -> IslandModel:
    model = IslandModel(
        Config(n_islands=n_islands, migration_ratio=0.5, elite_archive_size=10),
        rng=random.Random(0),
    )
    for island_id, island in enumerate(model.islands):
        parent = None
        for index in range(per_island):
            program = _program(index, island_id, parent=parent)
            island.add(program)
            parent = program
    return model


def _snapshot_identity(model: IslandModel) -> dict:
    return {
        program.id: (
            program.fitness,
            program.parent_id,
            list(program.lineage),
            program.generation,
        )
        for island in model.islands
        for program in island.elite_archive()
    }


@pytest.mark.parametrize("policy", POLICIES, ids=lambda p: p.name)
def test_seeded_migration_preserves_elite_ids_scores_and_parent_lineage(policy):
    model = _populated_model()
    before = _snapshot_identity(model)

    events = model.migrate_with_policy(policy, generation=25)

    assert events
    for event in events:
        record = event["lineage"]
        program_id = event["program_id"]
        fitness, parent_id, lineage, program_generation = before[program_id]
        assert record["schema"] == ISLAND_MIGRATION_LINEAGE_SCHEMA
        assert event["canonical_program_id"] == program_id
        assert event["clone_id"] is None
        assert record["program_id"] == program_id
        assert record["fitness"] == fitness
        assert record["parent_id"] == parent_id
        assert record["lineage"] == lineage
        assert record["program_generation"] == program_generation
        assert record["source_island"] == event["source_island"]
        assert record["target_island"] == event["target_island"]
        assert record["migration_generation"] == 25 == event["generation"]
        assert record["policy"] == policy.to_record()
        assert event["migration_policy"] == policy.name
        assert record["source_descriptors"]
        if policy.topology == "seeded_random_target":
            assert event["target_island"] != event["source_island"]
        else:
            assert event["target_island"] == (event["source_island"] + 1) % 4

    # Migrants are references to the same Program: ids, scores and parent
    # lineage are unchanged wherever the program now lives.
    after = {
        program.id: program
        for island in model.islands
        for program in island.elite_archive()
    }
    for program_id, (fitness, parent_id, lineage, generation) in before.items():
        program = after[program_id]
        assert (program.fitness, program.parent_id, program.lineage) == (
            fitness,
            parent_id,
            lineage,
        )
        assert program.generation == generation
    admitted = [event for event in events if event["admitted"]]
    assert admitted
    for event in admitted:
        placed = model.islands[event["target_island"]]
        assert event["program_id"] in {p.id for p in placed.elite_archive()}
        program = after[event["program_id"]]
        assert program.metadata["migration_placements"][-1] == event


@pytest.mark.parametrize("policy", POLICIES, ids=lambda p: p.name)
def test_same_seed_gives_identical_migrations_and_decisions(policy):
    first = _populated_model()
    second = _populated_model()

    first_events = [first.migrate_with_policy(policy, generation=g) for g in (5, 10)]
    second_events = [second.migrate_with_policy(policy, generation=g) for g in (5, 10)]

    assert first_events == second_events
    assert first.migration_decisions() == second.migration_decisions()


def test_different_seeds_change_seeded_routes():
    plans = set()
    for seed in range(8):
        model = _populated_model()
        model.migrate_with_policy(
            MigrationPolicy(topology="seeded_random_target", seed=seed), generation=1
        )
        (decision,) = model.migration_decisions()
        plans.add(
            tuple(route["target_island"] for route in decision["routes"])
        )
    assert len(plans) > 1


def test_migration_policy_rng_is_separate_from_sampling_rng():
    sampling_rng = random.Random(42)
    model = IslandModel(
        Config(n_islands=3, migration_ratio=1.0, elite_archive_size=10),
        rng=sampling_rng,
    )
    model.islands[0].add(_program(0, 0))
    state = sampling_rng.getstate()

    model.migrate_with_policy(
        MigrationPolicy(topology="seeded_random_target", seed=1), generation=1
    )

    assert sampling_rng.getstate() == state


def test_decision_records_rng_draws_and_placements():
    model = _populated_model()
    policy = MigrationPolicy(
        topology="seeded_random_target", selection="seeded_random_elites", seed=3
    )
    events = model.migrate_with_policy(policy, generation=50)

    (decision,) = model.migration_decisions()
    assert decision["schema"] == ISLAND_MIGRATION_DECISION_SCHEMA
    assert decision["generation"] == 50
    assert decision["policy"] == policy.to_record()
    assert decision["migration_sequence"] == events[0]["migration_sequence"]
    assert decision["rng"]["seed"] == 3
    assert decision["rng"]["consumed"] is True
    assert [draw["kind"] for draw in decision["rng"]["draws"]] == [
        "target",
        "migrants",
    ] * 4
    assert decision["placements"] == [
        {
            "program_id": event["program_id"],
            "source_island": event["source_island"],
            "target_island": event["target_island"],
            "admitted": event["admitted"],
            "reason": event["reason"],
        }
        for event in events
    ]
    for route in decision["routes"]:
        assert set(route["migrant_ids"]) <= set(
            decision["source_elite_ids"][route["source_island"]]
        )


def test_ring_top_policy_consumes_no_rng_and_matches_plain_migrate():
    plain = _populated_model()
    seeded = _populated_model()

    plain_events = plain.migrate()
    seeded_events = seeded.migrate_with_policy(MigrationPolicy(), generation=0)

    lineage_keys = {"generation", "migration_policy", "lineage", "target_descriptors"}
    assert [
        {k: v for k, v in event.items() if k not in lineage_keys}
        for event in seeded_events
    ] == plain_events
    (decision,) = seeded.migration_decisions()
    assert decision["rng"]["consumed"] is False
    assert decision["rng"]["draws"] == []


@pytest.mark.parametrize("policy", POLICIES, ids=lambda p: p.name)
def test_replay_rederives_recorded_routes_from_seed(policy):
    model = _populated_model()
    for generation in (5, 10, 15):
        model.migrate_with_policy(policy, generation=generation)

    rng = random.Random(policy.seed)
    for decision in model.migration_decisions():
        routes = replay_migration_decision(decision, rng)
        assert routes == decision["routes"]


def test_replay_rejects_tampered_routes_and_wrong_rng_state():
    model = _populated_model()
    policy = MigrationPolicy(topology="seeded_random_target", seed=9)
    model.migrate_with_policy(policy, generation=1)
    (decision,) = model.migration_decisions()

    with pytest.raises(ValueError, match="rng state"):
        replay_migration_decision(decision, random.Random(10))

    tampered = copy.deepcopy(decision)
    route = tampered["routes"][0]
    route["target_island"] = next(
        island
        for island in range(4)
        if island not in (route["source_island"], route["target_island"])
    )
    with pytest.raises(ValueError, match="do not match"):
        replay_migration_decision(tampered, random.Random(9))

    with pytest.raises(ValueError, match="recorded island migration decision"):
        replay_migration_decision({"schema": "other"}, random.Random(9))


@pytest.mark.parametrize("policy", POLICIES, ids=lambda p: p.name)
def test_apply_migration_decision_reproduces_placements_on_fresh_model(policy):
    original = _populated_model()
    original_events = [
        original.migrate_with_policy(policy, generation=g) for g in (5, 10)
    ]

    replica = _populated_model()
    replayed_events = [
        replica.apply_migration_decision(decision)
        for decision in original.migration_decisions()
    ]

    assert replayed_events == original_events
    for source, target in zip(original.islands, replica.islands):
        assert [p.id for p in source.elite_archive()] == [
            p.id for p in target.elite_archive()
        ]


def test_apply_migration_decision_rejects_mismatched_archive_state():
    original = _populated_model()
    original.migrate_with_policy(MigrationPolicy(seed=1), generation=1)
    (decision,) = original.migration_decisions()

    different = _populated_model(per_island=3)
    with pytest.raises(ValueError, match="source_elite_ids"):
        different.apply_migration_decision(decision)

    wrong_size = _populated_model(n_islands=3)
    with pytest.raises(ValueError, match="n_islands"):
        wrong_size.apply_migration_decision(decision)


def test_repeated_policy_migration_records_already_present_with_lineage():
    model = IslandModel(Config(n_islands=2, migration_ratio=1.0, elite_archive_size=10))
    program = _program(0, 0)
    model.islands[0].add(program)

    first = model.migrate_with_policy(MigrationPolicy(), generation=1)
    second = model.migrate_with_policy(MigrationPolicy(), generation=2)

    assert first[0]["admitted"] is True
    skipped = [event for event in second if event["program_id"] == program.id]
    assert {event["reason"] for event in skipped} == {"already_present"}
    assert all(event["lineage"]["migration_generation"] == 2 for event in skipped)
    assert program.metadata["migration_placements"] == first


def test_zero_ratio_policy_migration_is_a_recorded_no_op():
    model = IslandModel(Config(n_islands=2, migration_ratio=0.0, elite_archive_size=10))
    model.islands[0].add(_program(0, 0))
    assert model.migrate_with_policy(MigrationPolicy(seed=1), generation=1) == []
    assert model.migration_decisions() == []


def test_single_island_random_target_falls_back_to_self_without_draw():
    model = IslandModel(Config(n_islands=1, migration_ratio=1.0, elite_archive_size=10))
    model.islands[0].add(_program(0, 0))
    events = model.migrate_with_policy(
        MigrationPolicy(topology="seeded_random_target", seed=2), generation=1
    )
    assert [event["reason"] for event in events] == ["already_present"]
    (decision,) = model.migration_decisions()
    assert decision["rng"]["draws"] == []


@pytest.mark.parametrize(
    "kwargs, message",
    [
        ({"topology": "star"}, "topology"),
        ({"selection": "worst"}, "selection"),
        ({"seed": True}, "seed"),
        ({"seed": 1.5}, "seed"),
    ],
)
def test_migration_policy_validates_fields(kwargs, message):
    with pytest.raises(ValueError, match=message):
        MigrationPolicy(**kwargs)


@pytest.mark.parametrize("generation", [-1, True, 1.0, None])
def test_migrate_with_policy_rejects_bad_generation(generation):
    model = _populated_model()
    with pytest.raises(ValueError, match="generation"):
        model.migrate_with_policy(MigrationPolicy(), generation=generation)


def test_policy_record_round_trip_and_name_check():
    policy = MigrationPolicy(topology="seeded_random_target", seed=5)
    assert MigrationPolicy.from_record(policy.to_record()) == policy
    bad = {**policy.to_record(), "name": "ring+top_elites"}
    with pytest.raises(ValueError, match="name"):
        MigrationPolicy.from_record(bad)
