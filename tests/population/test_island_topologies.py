"""Configurable island migration topologies and stagnation-triggered migration.

Offline tests for issue #287. Every run is a fictional in-memory island model
or a fictional ProgramDatabase run in a temporary directory: no model
requests, evaluator subprocesses or private paths.
"""
from __future__ import annotations

import copy
import json
import random
from pathlib import Path

import pytest

from libreevolve.core.archive_event_replay import (
    ArchiveEventReplayEngine,
    ArchiveEventReplayMismatchError,
    load_archive_event_records,
    load_history_program_snapshots,
)
from libreevolve.core.config import ISLAND_MIGRATION_TOPOLOGIES, Config, ConfigError
from libreevolve.core.database import ProgramDatabase, validate_archive_state_snapshot
from libreevolve.population.islands import (
    IslandModel,
    MigrationPolicy,
    MigrationStagnationTracker,
    island_topology_policy,
    migration_targets,
    replay_migration_decision,
    validate_island_topology_policy,
)
from libreevolve.population.program import Program

TOPOLOGIES = list(ISLAND_MIGRATION_TOPOLOGIES)

OBJECTIVE_SCHEMA = {
    "metrics": [
        {
            "name": "score",
            "direction": "maximize",
            "primary": True,
            "bounds": [0.0, 1.0],
        }
    ],
    "primary_metric": "score",
    "primary_bounds": [0.0, 1.0],
    "metric_count": 1,
}


# --- helpers -----------------------------------------------------------------


def _program(index: int, island: int) -> Program:
    return Program(
        id=f"prog-{island}-{index}",
        code=f"def solve():\n    return {island * 100 + index}\n" + "x = 1\n" * index,
        fitness=0.1 + 0.05 * index + 0.01 * island,
        generation=index,
        evaluation={"is_valid": True},
    )


def _model(topology: str = "ring", n_islands: int = 5, **config) -> IslandModel:
    return IslandModel(
        Config(
            n_islands=n_islands,
            migration_ratio=0.5,
            elite_archive_size=10,
            migration_topology=topology,
            **config,
        ),
        rng=random.Random(0),
    )


def _populated(
    topology: str = "ring", n_islands: int = 5, per_island: int = 3
) -> IslandModel:
    model = _model(topology, n_islands)
    for island_id, island in enumerate(model.islands):
        for index in range(per_island):
            island.add(_program(index, island_id))
    return model


def _pairs(events: list[dict]) -> list[tuple[int, int]]:
    pairs: list[tuple[int, int]] = []
    for event in events:
        pair = (event["source_island"], event["target_island"])
        if pair not in pairs:
            pairs.append(pair)
    return pairs


def _db_config(tmp_path: Path, **overrides) -> Config:
    values = {
        "log_dir": str(tmp_path / "logs"),
        "problem_name": "fictional",
        "n_islands": 5,
        "migration_interval": 2,
    }
    values.update(overrides)
    return Config(**values)


def _db_program(index: int, *, valid: bool = True, generation: int = 1) -> Program:
    score = (index % 5) / 5.0
    return Program(
        id=f"cand-{index:03d}",
        code=f"x = {index}\n" + "# pad\n" * (index * 7),
        fitness=score + 0.01 * index,
        generation=generation,
        evaluation={"is_valid": valid},
        metrics={"score": score},
    )


def _db_run(tmp_path: Path, **overrides) -> tuple[ProgramDatabase, Config, Path]:
    """Admissions, invalid candidates and several migration rounds."""
    config = _db_config(tmp_path, **overrides)
    db = ProgramDatabase(config, objective_schema=OBJECTIVE_SCHEMA)
    db.maybe_migrate(2)  # before any elite exists: a round with no rows
    for index in range(15):
        program = _db_program(index, valid=index % 4 != 3)
        db.admit(program)
        if program.evaluation["is_valid"]:
            db.log(program)
        if index % 3 == 2:
            db.maybe_migrate(2)
    return db, config, Path(config.log_dir) / config.problem_name


def _migration_rows(run_dir: Path) -> list[dict]:
    return [
        row
        for row in load_archive_event_records(run_dir / "archive_events.jsonl")
        if row["event_type"] == "migration"
    ]


# --- graph definitions --------------------------------------------------------


def test_ring_targets_next_island():
    assert [migration_targets("ring", 5, i) for i in range(5)] == [
        [1], [2], [3], [4], [0]
    ]


def test_star_targets_hub_and_leaves():
    assert migration_targets("star", 5, 0) == [1, 2, 3, 4]
    assert [migration_targets("star", 5, i) for i in range(1, 5)] == [[0]] * 4


def test_all_to_all_targets_every_other_island():
    assert migration_targets("all_to_all", 4, 2) == [0, 1, 3]


def test_hypercube_power_of_two_is_complete_cube():
    assert [migration_targets("hypercube", 8, i) for i in range(8)] == [
        [1, 2, 4],
        [0, 3, 5],
        [0, 3, 6],
        [1, 2, 7],
        [0, 5, 6],
        [1, 4, 7],
        [2, 4, 7],
        [3, 5, 6],
    ]


@pytest.mark.parametrize(
    "n_islands, expected",
    [
        (3, [[1, 2], [0], [0]]),
        (5, [[1, 2, 4], [0, 3], [0, 3], [1, 2], [0]]),
        (6, [[1, 2, 4], [0, 3, 5], [0, 3], [1, 2], [0, 5], [1, 4]]),
    ],
)
def test_hypercube_non_power_of_two_drops_missing_vertices(n_islands, expected):
    # Incomplete hypercube: neighbours whose id is >= n are dropped.
    assert [migration_targets("hypercube", n_islands, i) for i in range(n_islands)] == expected


@pytest.mark.parametrize("topology", TOPOLOGIES)
@pytest.mark.parametrize("n_islands", range(2, 10))
def test_every_island_has_a_neighbour_and_no_self_loop(topology, n_islands):
    for source in range(n_islands):
        targets = migration_targets(topology, n_islands, source)
        assert targets, (topology, n_islands, source)
        assert source not in targets
        assert targets == sorted(set(targets))
        assert all(0 <= target < n_islands for target in targets)


@pytest.mark.parametrize("topology", ["star", "hypercube", "all_to_all"])
@pytest.mark.parametrize("n_islands", range(2, 10))
def test_non_ring_graphs_are_symmetric(topology, n_islands):
    for source in range(n_islands):
        for target in migration_targets(topology, n_islands, source):
            assert source in migration_targets(topology, n_islands, target)


@pytest.mark.parametrize("topology", TOPOLOGIES)
@pytest.mark.parametrize("n_islands", range(2, 10))
def test_every_island_is_reachable_as_a_target(topology, n_islands):
    receivers = {
        target
        for source in range(n_islands)
        for target in migration_targets(topology, n_islands, source)
    }
    assert receivers == set(range(n_islands))


@pytest.mark.parametrize("topology", TOPOLOGIES)
def test_single_island_routes_to_itself_like_ring(topology):
    assert migration_targets(topology, 1, 0) == [0]


@pytest.mark.parametrize(
    "args, message",
    [
        (("mesh", 4, 0), "topology"),
        (("seeded_random_target", 4, 0), "topology"),
        (("ring", 0, 0), "n_islands"),
        (("ring", True, 0), "n_islands"),
        (("ring", 4, 4), "out of range"),
        (("ring", 4, -1), "out of range"),
    ],
)
def test_migration_targets_rejects_bad_arguments(args, message):
    with pytest.raises(ValueError, match=message):
        migration_targets(*args)


# --- configuration ------------------------------------------------------------


def test_config_defaults_keep_ring_and_no_stagnation_trigger():
    config = Config()
    assert config.migration_topology == "ring"
    assert config.migration_stagnation_generations == 0


@pytest.mark.parametrize(
    "overrides",
    [
        {"migration_topology": "mesh"},
        {"migration_topology": "seeded_random_target"},
        {"migration_topology": None},
        {"migration_stagnation_generations": -1},
        {"migration_stagnation_generations": True},
        {"migration_stagnation_generations": 1.5},
    ],
)
def test_config_rejects_bad_topology_settings(overrides):
    with pytest.raises(ConfigError):
        Config(**overrides)


@pytest.mark.parametrize("topology", TOPOLOGIES)
def test_config_accepts_every_topology(topology):
    assert Config(migration_topology=topology).migration_topology == topology


# --- migrate() under each topology ---------------------------------------------


def test_default_ring_is_byte_identical_to_explicit_ring():
    default = IslandModel(
        Config(n_islands=5, migration_ratio=0.5, elite_archive_size=10),
        rng=random.Random(0),
    )
    explicit = _model("ring", 5)
    for model in (default, explicit):
        for island_id, island in enumerate(model.islands):
            for index in range(3):
                island.add(_program(index, island_id))
    default_events = default.migrate()
    explicit_events = explicit.migrate()
    assert json.dumps(default_events, sort_keys=True) == json.dumps(
        explicit_events, sort_keys=True
    )
    assert _pairs(default_events) == [(0, 1), (1, 2), (2, 3), (3, 4), (4, 0)]
    assert json.dumps(default.state_snapshot(), sort_keys=True) == json.dumps(
        explicit.state_snapshot(), sort_keys=True
    )


def test_ring_topology_policy_record_is_unchanged():
    assert island_topology_policy(5) == island_topology_policy(5, "ring")
    assert island_topology_policy(5)["status"] == "configured_synchronous_ring_topology"
    assert island_topology_policy(5)["non_ring_topologies_supported"] is False
    assert "no_non_ring_migration_topology" in island_topology_policy(5)["limitations"]


@pytest.mark.parametrize("topology", TOPOLOGIES)
@pytest.mark.parametrize("n_islands", [3, 4, 5])
def test_migrate_follows_configured_graph(topology, n_islands):
    model = _populated(topology, n_islands)
    events = model.migrate()
    expected = [
        (source, target)
        for source in range(n_islands)
        for target in migration_targets(topology, n_islands, source)
    ]
    assert _pairs(events) == expected
    assert {event["migration_sequence"] for event in events} == {1}


@pytest.mark.parametrize("topology", TOPOLOGIES)
def test_migrants_are_source_elites_sent_to_every_target(topology):
    model = _populated(topology, 5)
    source_elites = [
        [program.id for program in island.elite_archive()] for island in model.islands
    ]
    events = model.migrate()
    for source in range(5):
        expected_ids = source_elites[source][: max(1, -(-len(source_elites[source]) // 2))]
        for target in migration_targets(topology, 5, source):
            sent = [
                event["program_id"]
                for event in events
                if event["source_island"] == source and event["target_island"] == target
            ]
            assert sent == expected_ids


@pytest.mark.parametrize("topology", TOPOLOGIES)
def test_migrate_is_deterministic(topology):
    first = _populated(topology, 5).migrate()
    second = _populated(topology, 5).migrate()
    assert first == second


@pytest.mark.parametrize("topology", TOPOLOGIES)
def test_round_snapshot_prevents_same_round_relay(topology):
    # Only island 1 has elites: nothing it sends is forwarded again this round.
    model = _model(topology, 5)
    model.islands[1].add(_program(0, 1))
    events = model.migrate()
    assert {event["source_island"] for event in events} == {1}
    assert sorted(event["target_island"] for event in events) == migration_targets(
        topology, 5, 1
    )


@pytest.mark.parametrize("topology", ["star", "hypercube", "all_to_all"])
@pytest.mark.parametrize("seed", [0, 7, 1234])
def test_seeded_policy_migration_is_deterministic_and_replayable(topology, seed):
    policy = MigrationPolicy(topology=topology, selection="seeded_random_elites", seed=seed)
    left = _populated("ring", 5)
    right = _populated("ring", 5)
    left_events = left.migrate_with_policy(policy, generation=3)
    right_events = right.migrate_with_policy(policy, generation=3)
    assert left_events == right_events
    (decision,) = left.migration_decisions()
    expected_pairs = [
        (source, target)
        for source in range(5)
        for target in migration_targets(topology, 5, source)
    ]
    assert [
        (route["source_island"], route["target_island"]) for route in decision["routes"]
    ] == expected_pairs
    # one migrant draw per source island, shared by all of its routes
    assert [draw["kind"] for draw in decision["rng"]["draws"]] == ["migrants"] * 5
    assert replay_migration_decision(decision, random.Random(seed)) == decision["routes"]
    clone = _populated("ring", 5)
    assert clone.apply_migration_decision(decision) == left_events


@pytest.mark.parametrize("topology", ["star", "hypercube", "all_to_all"])
def test_deterministic_graph_policy_uses_no_rng(topology):
    policy = MigrationPolicy(topology=topology, seed=5)
    assert policy.uses_rng is False
    model = _populated("ring", 4)
    model.migrate_with_policy(policy, generation=1)
    (decision,) = model.migration_decisions()
    assert decision["rng"]["consumed"] is False
    assert decision["rng"]["draws"] == []


# --- topology policy record and restore ------------------------------------------


@pytest.mark.parametrize("topology", ["star", "hypercube", "all_to_all"])
def test_non_ring_snapshot_reports_its_topology(topology):
    model = _populated(topology, 4)
    model.migrate()
    policy = model.state_snapshot()["topology_policy"]
    assert policy["migration_topology"] == topology
    assert policy["non_ring_topologies_supported"] is True
    assert policy["alphaevolve_policy_ready"] is False
    assert validate_island_topology_policy(policy, 4) == policy
    assert validate_island_topology_policy(policy, 4, topology) == policy
    assert validate_archive_state_snapshot(model.state_snapshot())["topology_policy"] == policy


@pytest.mark.parametrize("topology", TOPOLOGIES)
def test_snapshot_restores_into_same_topology(topology):
    model = _populated(topology, 4)
    model.migrate()
    snapshot = model.state_snapshot()
    restored = _model(topology, 4)
    result = restored.restore_cursor_state(copy.deepcopy(snapshot))
    assert result["topology_policy"]["migration_topology"] == topology
    assert restored.state_snapshot()["migration_sequence"] == 1


def test_snapshot_refuses_restore_into_other_topology():
    snapshot = _populated("star", 4).state_snapshot()
    with pytest.raises(ValueError, match="configured topology"):
        _model("ring", 4).restore_cursor_state(snapshot)
    ring_snapshot = _populated("ring", 4).state_snapshot()
    with pytest.raises(ValueError, match="configured topology"):
        _model("hypercube", 4).restore_cursor_state(ring_snapshot)


def test_snapshot_without_topology_policy_defaults_to_configured_topology():
    snapshot = _populated("all_to_all", 4).state_snapshot()
    del snapshot["topology_policy"]
    result = _model("all_to_all", 4).restore_cursor_state(snapshot)
    assert result["topology_policy"] == island_topology_policy(4, "all_to_all")


@pytest.mark.parametrize(
    "change",
    [
        {"non_ring_topologies_supported": False},
        {"status": "configured_synchronous_ring_topology"},
        {"migration_topology": "mesh"},
        {"alphaevolve_policy_ready": True},
    ],
)
def test_topology_policy_rejects_inconsistent_records(change):
    record = {**island_topology_policy(4, "star"), **change}
    with pytest.raises(ValueError):
        validate_island_topology_policy(record, 4)


def test_ring_policy_cannot_claim_non_ring_support():
    record = {**island_topology_policy(4), "non_ring_topologies_supported": True}
    with pytest.raises(ValueError, match="non_ring_topologies_supported"):
        validate_island_topology_policy(record, 4)


# --- stagnation trigger -----------------------------------------------------------


def test_stagnation_tracker_disabled_by_default():
    model = _populated("ring", 3)
    for generation in range(1, 50):
        assert model.stagnant_islands(generation) == []


def test_stagnation_tracker_counts_generations_without_improvement():
    model = _model("ring", 2, migration_stagnation_generations=3)
    model.islands[0].add(_program(0, 0))
    assert model.stagnant_islands(1) == []  # first observation starts clocks
    assert model.stagnant_islands(2) == []
    assert model.stagnant_islands(3) == []
    assert model.stagnant_islands(4) == [0]  # island 0: 3 generations flat
    # island 1 is still empty: nothing to compare, so never stagnant
    model.islands[0].add(_program(5, 0))  # improves island 0's best
    assert model.stagnant_islands(5) == []
    model.islands[1].add(_program(0, 1))  # island 1 gets its first best
    assert model.stagnant_islands(6) == []
    assert model.stagnant_islands(8) == [0]
    assert model.stagnant_islands(9) == [0, 1]
    model.note_migration_round(9)
    assert model.stagnant_islands(11) == []
    assert model.stagnant_islands(12) == [0, 1]


def test_stagnation_tracker_validates_settings():
    with pytest.raises(ValueError, match="non-negative"):
        MigrationStagnationTracker(2, -1)
    tracker = MigrationStagnationTracker(2, 2)
    with pytest.raises(ValueError, match="generation"):
        tracker.observe([], -1)


def _admit(db: ProgramDatabase, program: Program) -> None:
    db.admit(program)
    if program.evaluation["is_valid"]:
        db.log(program)


@pytest.mark.parametrize("topology", TOPOLOGIES)
def test_stagnation_triggers_extra_round_between_scheduled_rounds(tmp_path, topology):
    config = _db_config(
        tmp_path,
        n_islands=4,
        migration_interval=0,
        migration_topology=topology,
        migration_stagnation_generations=2,
    )
    db = ProgramDatabase(config, objective_schema=OBJECTIVE_SCHEMA)
    for index in range(4):
        _admit(db, _db_program(index))
    run_dir = Path(config.log_dir) / config.problem_name
    assert db.maybe_migrate(1) == []
    assert db.maybe_migrate(2) == []
    events = db.maybe_migrate(3)  # islands flat for 2 generations
    assert events
    rows = _migration_rows(run_dir)
    assert len(rows) == len(events)
    assert db.archive_state_snapshot()["migration_sequence"] == 1
    assert db.maybe_migrate(4) == []  # clocks restarted after the round
    assert db.maybe_migrate(5)
    assert db.archive_state_snapshot()["migration_sequence"] == 2
    assert db.replay_archive_events()["status"] == "verified"


def test_improving_islands_do_not_trigger_stagnation_rounds(tmp_path):
    config = _db_config(
        tmp_path,
        n_islands=1,
        migration_interval=0,
        migration_stagnation_generations=2,
    )
    db = ProgramDatabase(config, objective_schema=OBJECTIVE_SCHEMA)
    for generation in range(1, 8):
        _admit(db, _db_program(generation * 5 + 4, generation=generation))
        assert db.maybe_migrate(generation) == []
    assert db.archive_state_snapshot()["migration_sequence"] == 0


def test_without_stagnation_setting_only_scheduled_rounds_run(tmp_path):
    config = _db_config(tmp_path, n_islands=3, migration_interval=5)
    db = ProgramDatabase(config, objective_schema=OBJECTIVE_SCHEMA)
    for index in range(3):
        _admit(db, _db_program(index))
    ran = [gen for gen in range(1, 16) if db.maybe_migrate(gen)]
    assert ran == [5, 10, 15]


# --- archive_events.jsonl rows -------------------------------------------------------


@pytest.mark.parametrize("topology", TOPOLOGIES)
def test_migration_rows_log_source_target_and_program_ids(tmp_path, topology):
    db, _config, run_dir = _db_run(tmp_path, migration_topology=topology)
    rows = _migration_rows(run_dir)
    assert rows
    archived = {program.id for program in db.all_programs()}
    for row in rows:
        assert row["record_schema"] == "libreevolve.archive_event.v1"
        assert isinstance(row["source_island"], int)
        assert isinstance(row["target_island"], int)
        assert row["target_island"] in migration_targets(topology, 5, row["source_island"])
        assert row["program_id"] in archived
        assert row["canonical_program_id"] == row["program_id"]


@pytest.mark.parametrize("topology", TOPOLOGIES)
def test_rejected_and_invalid_programs_never_migrate(tmp_path, topology):
    config = _db_config(tmp_path, n_islands=4, migration_topology=topology)
    db = ProgramDatabase(config, objective_schema=OBJECTIVE_SCHEMA)
    good = [_db_program(index) for index in (1, 2, 4)]
    invalid = _db_program(7, valid=False)
    below = Program(
        id="cand-below",
        code="x = -1\n",
        fitness=-0.5,
        generation=1,
        evaluation={"is_valid": True},
        metrics={"score": 0.0},
    )
    for program in [*good, invalid, below]:
        db.admit(program)
    for program in good:
        db.log(program)
    for generation in (2, 4, 6):
        db.maybe_migrate(generation)
    rows = _migration_rows(Path(config.log_dir) / config.problem_name)
    assert rows
    migrated = {row["program_id"] for row in rows}
    assert invalid.id not in migrated
    assert below.id not in migrated
    assert migrated <= {program.id for program in good}


# --- archive event replay for every topology --------------------------------------------


@pytest.mark.parametrize("topology", TOPOLOGIES)
@pytest.mark.parametrize("n_islands", [4, 5])
def test_replay_verifies_runs_for_every_topology(tmp_path, topology, n_islands):
    db, _config, _run_dir = _db_run(
        tmp_path, migration_topology=topology, n_islands=n_islands
    )
    result = db.replay_archive_events()
    assert result["status"] == "verified"
    assert result["migration_event_count"] > 0
    assert result["archive_state_match"] is True
    assert (
        result["archive_state"]["topology_policy"]["migration_topology"] == topology
    )


@pytest.mark.parametrize("topology", TOPOLOGIES)
def test_replay_verifies_stagnation_triggered_rounds(tmp_path, topology):
    config = _db_config(
        tmp_path,
        migration_interval=4,
        migration_topology=topology,
        migration_stagnation_generations=1,
    )
    db = ProgramDatabase(config, objective_schema=OBJECTIVE_SCHEMA)
    for generation in range(1, 9):
        for offset in range(2):
            index = generation * 2 + offset
            _admit(db, _db_program(index, valid=index % 5 != 4, generation=generation))
        db.maybe_migrate(generation)
    assert db.archive_state_snapshot()["migration_sequence"] > 2
    assert db.replay_archive_events()["status"] == "verified"


@pytest.mark.parametrize("topology", TOPOLOGIES)
def test_replay_run_dir_verifies_every_topology(tmp_path, topology):
    db, config, run_dir = _db_run(tmp_path, migration_topology=topology)
    records = load_archive_event_records(run_dir / "archive_events.jsonl")
    programs = load_history_program_snapshots(run_dir / "history.jsonl")
    result = ArchiveEventReplayEngine(config, metric_order=["score"]).replay(
        records,
        programs,
        expected_state=db.archive_state_snapshot(),
        admission_stream_commitment=db.admission_stream_commitment(),
    )
    assert result["status"] == "verified"


@pytest.mark.parametrize(
    "recorded, replayed",
    [("star", "ring"), ("ring", "all_to_all"), ("hypercube", "star")],
)
def test_replay_under_a_different_topology_is_a_mismatch(tmp_path, recorded, replayed):
    _db, config, run_dir = _db_run(tmp_path, migration_topology=recorded)
    other = _db_config(tmp_path, migration_topology=replayed)
    records = load_archive_event_records(run_dir / "archive_events.jsonl")
    programs = load_history_program_snapshots(run_dir / "history.jsonl")
    with pytest.raises(ArchiveEventReplayMismatchError):
        ArchiveEventReplayEngine(other, metric_order=["score"]).replay(records, programs)
