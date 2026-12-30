"""Offline tests for deterministic archive event replay (issue #241).

Every run here is a fictional ProgramDatabase run in a temporary directory.
No model requests, evaluator subprocesses or private run paths are used.
"""

from __future__ import annotations

import copy
import json
from pathlib import Path

import pytest

from libreevolve.core.archive_event_replay import (
    ARCHIVE_EVENT_REPLAY_SCHEMA,
    ArchiveEventReplayEngine,
    ArchiveEventReplayError,
    ArchiveEventReplayMismatchError,
    build_admission_stream_commitment,
    check_admission_stream_commitment,
    load_archive_event_records,
    load_history_program_snapshots,
    replay_archive_events,
    validate_admission_stream_commitment,
)
from libreevolve.core.config import Config
from libreevolve.core.database import (
    ARCHIVE_ADMISSION_COMMITMENT_SCHEMA,
    ProgramDatabase,
)
from libreevolve.population.program import Program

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


def _config(tmp_path: Path, **overrides) -> Config:
    values = {
        "log_dir": str(tmp_path / "logs"),
        "problem_name": "fictional",
        "n_islands": 3,
        "migration_interval": 2,
    }
    values.update(overrides)
    return Config(**values)


def _program(
    index: int, *, valid: bool = True, parent_id: str | None = None
) -> Program:
    score = (index % 5) / 5.0
    return Program(
        id=f"cand-{index:03d}",
        code=f"x = {index}\n" + "# pad\n" * (index * 7),
        fitness=score + 0.01 * index,
        generation=1,
        parent_id=parent_id,
        lineage=[parent_id] if parent_id is not None else [],
        evaluation={"is_valid": valid},
        metrics={"score": score},
    )


def _run(tmp_path: Path, **overrides) -> tuple[ProgramDatabase, Config, Path]:
    """A fictional run: an empty migration round, admissions, rejections, migrations."""
    config = _config(tmp_path, **overrides)
    db = ProgramDatabase(config, objective_schema=OBJECTIVE_SCHEMA)
    db.maybe_migrate(2)  # runs before any elite exists, so it writes no rows
    for index in range(12):
        program = _program(index, valid=index % 4 != 3)
        db.admit(program)
        if program.evaluation["is_valid"]:
            db.log(program)
        if index % 3 == 2:
            db.maybe_migrate(2)
    return db, config, Path(config.log_dir) / config.problem_name


def _engine(config: Config) -> ArchiveEventReplayEngine:
    return ArchiveEventReplayEngine(config, metric_order=["score"])


def _records(run_dir: Path) -> list[dict]:
    return load_archive_event_records(run_dir / "archive_events.jsonl")


def _programs(run_dir: Path) -> dict[str, Program]:
    return load_history_program_snapshots(run_dir / "history.jsonl")


def _first_index(records: list[dict], predicate) -> int:
    return next(index for index, record in enumerate(records) if predicate(record))


def _archived(record: dict) -> bool:
    return record["event_type"] == "admission" and record["archive_sequence"] is not None


@pytest.fixture
def visit_balanced_run(tmp_path) -> tuple[ProgramDatabase, Config, Program, Program]:
    config = _config(tmp_path, parent_selection_strategy="visit_balanced")
    db = ProgramDatabase(config, objective_schema=OBJECTIVE_SCHEMA)
    seed = _program(0)
    child = _program(1, parent_id=seed.id)
    for program in (seed, child):
        assert db.admit(program)["admitted"] is True
        db.log(program)
    return db, config, seed, child


# --- deterministic reconstruction -------------------------------------------


def test_database_replay_verifies_its_own_run(tmp_path):
    db, _config_, _run_dir = _run(tmp_path)

    result = db.replay_archive_events()

    assert result["schema"] == ARCHIVE_EVENT_REPLAY_SCHEMA
    assert result["status"] == "verified"
    assert result["archive_state_match"] is True
    assert result["admission_stream_committed"] is True
    assert result["admission_event_count"] == 12
    assert result["migration_event_count"] > 0
    assert result["empty_migration_round_count"] == 1
    assert result["migration_round_count"] == 5
    # Invalid candidates are not written to history.jsonl, so their
    # pre-archive rejection cannot be re-derived and is counted instead.
    assert result["unverified_rejection_count"] == 3
    assert result["admission_stream_commitment"] == db.admission_stream_commitment()
    assert result["archive_state"] == json.loads(json.dumps(db.archive_state_snapshot()))


def test_enabled_parsimony_is_recorded_and_replayed(tmp_path):
    config = _config(tmp_path, n_islands=1, map_elites_bins=1, parsimony_tiebreaker=True)
    db = ProgramDatabase(config, objective_schema=OBJECTIVE_SCHEMA)
    long = Program(id="long", code="x = 1\ny = x + 1\n", fitness=0.5,
                   evaluation={"is_valid": True}, metrics={"score": 0.5})
    short = Program(id="short", code="x = 1\n", fitness=0.5,
                    evaluation={"is_valid": True}, metrics={"score": 0.5})
    for program in (long, short):
        db.admit(program)
        db.log(program)
    run_dir = Path(config.log_dir) / config.problem_name
    manifest = json.loads((run_dir / "manifest.json").read_text())
    assert manifest["config"]["parsimony_tiebreaker"] is True
    assert db._islands.islands[0]._grid[(0, 0, 0)].id == short.id
    assert db.replay_archive_events()["status"] == "verified"


def test_replay_verifies_saved_parent_visits(visit_balanced_run):
    db, config, seed, _child = visit_balanced_run
    expected = db.archive_state_snapshot()
    assert expected["offspring_count_by_program_id"] == {seed.id: 1}
    db.update_manifest_runtime(
        {
            "history": {
                "archive_state": expected,
                "archive_admission_stream_commitment": db.admission_stream_commitment(),
            }
        }
    )

    run_dir = Path(config.log_dir) / config.problem_name
    result = _engine(config).replay_run_dir(run_dir)

    assert result["status"] == "verified"
    assert result["admission_event_count"] == 2
    assert result["archive_state"]["offspring_count_by_program_id"] == {seed.id: 1}


def test_replay_counts_a_logged_below_threshold_child(visit_balanced_run):
    db, _config_, seed, _child = visit_balanced_run
    low = _program(2, parent_id=seed.id)
    assert db.admit(low, threshold=0.5)["reason"] == "below_threshold"
    db.log(low)
    assert db.archive_state_snapshot()["offspring_count_by_program_id"] == {seed.id: 2}

    result = db.replay_archive_events()

    assert result["status"] == "verified"
    assert result["admission_event_count"] == 3
    assert result["unverified_rejection_count"] == 0
    assert result["archive_state"]["offspring_count_by_program_id"] == {seed.id: 2}


def test_replay_reports_parent_visit_mismatch_for_unlogged_invalid_child(
    visit_balanced_run,
):
    db, config, seed, _child = visit_balanced_run
    invalid = _program(2, valid=False, parent_id=seed.id)
    assert db.admit(invalid)["reason"] == "invalid_evaluation"
    assert db.archive_state_snapshot()["offspring_count_by_program_id"] == {seed.id: 2}
    run_dir = Path(config.log_dir) / config.problem_name
    programs = _programs(run_dir)
    assert invalid.id not in programs

    diagnostic = _engine(config).replay(_records(run_dir), programs)

    assert diagnostic["status"] == "diagnostic"
    assert diagnostic["unverified_rejection_count"] == 1
    assert diagnostic["archive_state"]["offspring_count_by_program_id"] == {seed.id: 1}
    with pytest.raises(ArchiveEventReplayMismatchError) as excinfo:
        db.replay_archive_events()
    assert excinfo.value.code == "archive_state_mismatch"
    assert excinfo.value.details == {
        "path": f"$.offspring_count_by_program_id.{seed.id}",
        "expected": 2,
        "actual": 1,
    }


def test_replay_ignores_migrations_and_history_only_rows_for_parent_visits(
    visit_balanced_run,
):
    db, _config_, seed, child = visit_balanced_run
    history_only = _program(2, parent_id=seed.id)
    db.log(history_only)
    migrations = db.maybe_migrate(2)
    assert any(event["program_id"] == child.id for event in migrations)

    result = db.replay_archive_events()

    assert result["status"] == "verified"
    assert result["admission_event_count"] == 2
    assert result["migration_event_count"] == len(migrations)
    assert result["archive_state"]["offspring_count_by_program_id"] == {seed.id: 1}


def test_replay_is_deterministic_and_leaves_inputs_untouched(tmp_path):
    db, config, run_dir = _run(tmp_path)
    records = _records(run_dir)
    programs = _programs(run_dir)
    records_before = copy.deepcopy(records)
    metadata_before = {key: copy.deepcopy(p.metadata) for key, p in programs.items()}
    stream_bytes = (run_dir / "archive_events.jsonl").read_bytes()

    kwargs = {
        "expected_state": db.archive_state_snapshot(),
        "admission_stream_commitment": db.admission_stream_commitment(),
    }
    first = _engine(config).replay(records, programs, **kwargs)
    second = replay_archive_events(
        records, list(programs.values()), config, metric_order=["score"], **kwargs
    )

    assert first == second
    assert records == records_before
    assert {key: p.metadata for key, p in programs.items()} == metadata_before
    assert (run_dir / "archive_events.jsonl").read_bytes() == stream_bytes


def test_replay_run_dir_uses_persisted_manifest_evidence(tmp_path):
    db, config, run_dir = _run(tmp_path)
    engine = _engine(config)

    # Without runtime evidence the replay is only diagnostic.
    assert engine.replay_run_dir(run_dir)["status"] == "diagnostic"

    # Manifests saved before the parsimony option have no such island field.
    state = db.archive_state_snapshot()
    for island in state["archive_contents"]["islands"]:
        island["archive"].pop("parsimony_tiebreaker", None)
    db.update_manifest_runtime(
        {
            "history": {
                "archive_state": state,
                "archive_admission_stream_commitment": db.admission_stream_commitment(),
            }
        }
    )
    assert engine.replay_run_dir(run_dir)["status"] == "verified"


def test_replay_without_expected_state_is_diagnostic(tmp_path):
    _db, config, run_dir = _run(tmp_path)

    result = _engine(config).replay(_records(run_dir), _programs(run_dir))

    assert result["status"] == "diagnostic"
    assert result["archive_state_match"] is None
    assert result["admission_stream_committed"] is False


def test_empty_stream_replays_to_empty_archive(tmp_path):
    config = _config(tmp_path)
    db = ProgramDatabase(config, objective_schema=OBJECTIVE_SCHEMA)
    commitment = db.admission_stream_commitment()

    assert commitment["count"] == 0
    assert commitment["first_sequence"] is None
    result = _engine(config).replay(
        [],
        {},
        expected_state=db.archive_state_snapshot(),
        admission_stream_commitment=commitment,
    )
    assert result["status"] == "verified"
    assert result["event_count"] == 0


def test_restored_database_refuses_replay_from_empty_archive(tmp_path):
    db, _config_, _run_dir = _run(tmp_path)
    restored = ProgramDatabase(
        _config(tmp_path / "second"),
        objective_schema=OBJECTIVE_SCHEMA,
        archive_state_snapshot=db.archive_state_snapshot(),
    )

    with pytest.raises(ArchiveEventReplayError) as excinfo:
        restored.replay_archive_events()
    assert excinfo.value.code == "restored_archive_not_replayable"


# --- admission stream commitment --------------------------------------------


def test_commitment_tracks_written_admission_rows(tmp_path):
    db, _config_, run_dir = _run(tmp_path)
    commitment = db.admission_stream_commitment()

    assert commitment["schema"] == ARCHIVE_ADMISSION_COMMITMENT_SCHEMA
    assert commitment == {
        "schema": ARCHIVE_ADMISSION_COMMITMENT_SCHEMA,
        "complete": True,
        "count": 12,
        "first_sequence": 1,
        "last_sequence": 12,
        "sha256": commitment["sha256"],
    }
    assert build_admission_stream_commitment(_records(run_dir)) == commitment
    assert validate_admission_stream_commitment(commitment) == commitment


def test_altered_admission_row_breaks_commitment(tmp_path):
    db, config, run_dir = _run(tmp_path)
    records = _records(run_dir)
    index = _first_index(records, _archived)
    records[index]["threshold"] = -1.0  # not re-derived by replay; only the commitment sees it

    with pytest.raises(ArchiveEventReplayMismatchError) as excinfo:
        _engine(config).replay(
            records,
            _programs(run_dir),
            admission_stream_commitment=db.admission_stream_commitment(),
        )
    assert excinfo.value.code == "admission_stream_mismatch"
    assert excinfo.value.details["fields"] == ["sha256"]


def test_truncated_admission_stream_breaks_commitment(tmp_path):
    db, config, run_dir = _run(tmp_path)
    records = _records(run_dir)
    last_admission = max(
        index for index, record in enumerate(records) if record["event_type"] == "admission"
    )
    truncated = records[:last_admission]

    with pytest.raises(ArchiveEventReplayMismatchError) as excinfo:
        check_admission_stream_commitment(truncated, db.admission_stream_commitment())
    assert excinfo.value.code == "admission_stream_mismatch"
    assert {"count", "last_sequence", "sha256"} <= set(excinfo.value.details["fields"])


@pytest.mark.parametrize(
    ("change", "message"),
    [
        (lambda c: c.pop("sha256"), "fields"),
        (lambda c: c.update(extra=1), "fields"),
        (lambda c: c.update(schema="other.v1"), "schema"),
        (lambda c: c.update(complete=False), "complete"),
        (lambda c: c.update(count=-1), "count"),
        (lambda c: c.update(count=True), "count"),
        (lambda c: c.update(first_sequence=2), "sequences"),
        (lambda c: c.update(sha256="A" * 64), "sha256"),
    ],
)
def test_malformed_commitment_is_rejected(tmp_path, change, message):
    db, _config_, _run_dir = _run(tmp_path)
    commitment = db.admission_stream_commitment()
    change(commitment)

    with pytest.raises(ArchiveEventReplayError, match=message) as excinfo:
        validate_admission_stream_commitment(commitment)
    assert excinfo.value.code == "invalid_admission_stream_commitment"
    assert not isinstance(excinfo.value, ArchiveEventReplayMismatchError)


# --- admission and descriptor mismatches ------------------------------------


def test_admission_outcome_mismatch_without_commitment(tmp_path):
    _db, config, run_dir = _run(tmp_path)
    records = _records(run_dir)
    index = _first_index(records, _archived)
    records[index]["island_id"] = (records[index]["island_id"] + 1) % 3

    with pytest.raises(ArchiveEventReplayMismatchError) as excinfo:
        _engine(config).replay(records, _programs(run_dir))
    assert excinfo.value.code == "admission_outcome_mismatch"
    assert excinfo.value.event_index == index
    assert excinfo.value.details["path"] == "island_id"


def test_persisted_descriptor_drift_is_detected(tmp_path):
    _db, config, run_dir = _run(tmp_path)
    records = _records(run_dir)
    index = _first_index(records, lambda r: _archived(r) and r.get("descriptors"))
    name = sorted(records[index]["descriptors"])[0]
    records[index]["descriptors"][name] = records[index]["descriptors"][name] + 0.25

    with pytest.raises(ArchiveEventReplayMismatchError) as excinfo:
        _engine(config).replay(records, _programs(run_dir))
    assert excinfo.value.code == "descriptor_drift"
    assert excinfo.value.event_index == index


def test_replay_under_different_descriptor_axes_is_drift(tmp_path):
    _db, _config_, run_dir = _run(tmp_path)
    drifted = _config(
        tmp_path / "other", map_elites_descriptor_axes=["performance", "complexity", "metric:score"]
    )

    with pytest.raises(ArchiveEventReplayMismatchError) as excinfo:
        _engine(drifted).replay(_records(run_dir), _programs(run_dir))
    assert excinfo.value.code == "descriptor_drift"


def test_expected_state_descriptor_policy_drift_is_detected(tmp_path):
    db, config, run_dir = _run(tmp_path)
    expected = db.archive_state_snapshot()
    policy = expected["archive_contents"]["islands"][0]["archive"]["descriptor_policy"]
    policy["diversity"] = "a_different_descriptor_definition"

    with pytest.raises(ArchiveEventReplayMismatchError) as excinfo:
        _engine(config).replay(_records(run_dir), _programs(run_dir), expected_state=expected)
    assert excinfo.value.code == "descriptor_drift"


def test_expected_state_counter_mismatch_is_detected(tmp_path):
    db, config, run_dir = _run(tmp_path)
    expected = db.archive_state_snapshot()
    expected["next_island_id"] = (expected["next_island_id"] + 1) % 3

    with pytest.raises(ArchiveEventReplayMismatchError) as excinfo:
        _engine(config).replay(_records(run_dir), _programs(run_dir), expected_state=expected)
    assert excinfo.value.code == "archive_state_mismatch"
    assert excinfo.value.details["path"] == "$.next_island_id"


def test_pre_archive_rejection_is_rederived_when_snapshot_exists(tmp_path):
    config = _config(tmp_path)
    db = ProgramDatabase(config, objective_schema=OBJECTIVE_SCHEMA)
    low = _program(0)  # fitness 0.0 passes threshold 0.0; raise the bar instead
    db.admit(low, threshold=0.5)
    db.log(low)
    run_dir = Path(config.log_dir) / config.problem_name
    records = _records(run_dir)
    assert records[0]["reason"] == "below_threshold"

    result = _engine(config).replay(records, _programs(run_dir))
    assert result["unverified_rejection_count"] == 0

    records[0]["threshold"] = 0.0
    with pytest.raises(ArchiveEventReplayMismatchError) as excinfo:
        _engine(config).replay(records, _programs(run_dir))
    assert excinfo.value.code == "admission_outcome_mismatch"


def test_archived_admission_without_snapshot_is_rejected(tmp_path):
    _db, config, run_dir = _run(tmp_path)
    records = _records(run_dir)
    programs = _programs(run_dir)
    index = _first_index(records, _archived)
    del programs[records[index]["program_id"]]

    with pytest.raises(ArchiveEventReplayError) as excinfo:
        _engine(config).replay(records, programs)
    assert excinfo.value.code == "missing_program_snapshot"


# --- migration rounds ------------------------------------------------------


def test_altered_migration_row_is_detected(tmp_path):
    _db, config, run_dir = _run(tmp_path)
    records = _records(run_dir)
    index = _first_index(records, lambda r: r["event_type"] == "migration")
    records[index]["target_island"] = (records[index]["target_island"] + 1) % 3

    with pytest.raises(ArchiveEventReplayMismatchError) as excinfo:
        _engine(config).replay(records, _programs(run_dir))
    assert excinfo.value.code == "migration_outcome_mismatch"
    assert excinfo.value.event_index == index


def test_deleted_migration_round_is_detected(tmp_path):
    _db, config, run_dir = _run(tmp_path)
    records = _records(run_dir)
    rounds = sorted({r["migration_sequence"] for r in records if r["event_type"] == "migration"})
    middle = rounds[1]
    kept = [
        r for r in records
        if not (r["event_type"] == "migration" and r["migration_sequence"] == middle)
    ]

    with pytest.raises(ArchiveEventReplayMismatchError) as excinfo:
        _engine(config).replay(kept, _programs(run_dir))
    assert excinfo.value.code == "missing_migration_round"


def test_expected_state_requires_trailing_rounds_in_stream(tmp_path):
    db, config, run_dir = _run(tmp_path)
    expected = db.archive_state_snapshot()
    expected["migration_sequence"] += 1

    with pytest.raises(ArchiveEventReplayMismatchError) as excinfo:
        _engine(config).replay(_records(run_dir), _programs(run_dir), expected_state=expected)
    assert excinfo.value.code == "missing_migration_round"


# --- row validation ---------------------------------------------------------


@pytest.mark.parametrize(
    "mutate",
    [
        lambda rows, i: rows[i].update(unexpected_field=1),
        lambda rows, i: rows[i].pop("reason"),
        lambda rows, i: rows[i].update(record_schema="libreevolve.archive_event.v2"),
        lambda rows, i: rows[i].update(admission_sequence=rows[i]["admission_sequence"] + 1),
        lambda rows, i: rows[i].update(canonical_program_id="someone-else"),
        lambda rows, i: rows[i].update(event_type="eviction"),
        lambda rows, i: rows[i].update(admitted="yes"),
    ],
)
def test_malformed_rows_fail_before_replay(tmp_path, mutate):
    _db, config, run_dir = _run(tmp_path)
    records = _records(run_dir)
    index = _first_index(records, _archived)
    mutate(records, index)

    with pytest.raises(ArchiveEventReplayError) as excinfo:
        _engine(config).replay(records, _programs(run_dir))
    assert excinfo.value.code in {"invalid_event_row", "invalid_event_order"}
    assert not isinstance(excinfo.value, ArchiveEventReplayMismatchError)


def test_interleaved_migration_round_is_invalid_order(tmp_path):
    _db, config, run_dir = _run(tmp_path)
    records = _records(run_dir)
    first = _first_index(records, lambda r: r["event_type"] == "migration")
    later = _first_index(
        records,
        lambda r: r["event_type"] == "migration"
        and r["migration_sequence"] != records[first]["migration_sequence"],
    )
    reordered = records[:]
    reordered.insert(later + 1, copy.deepcopy(records[first]))

    with pytest.raises(ArchiveEventReplayError) as excinfo:
        _engine(config).replay(reordered, _programs(run_dir))
    assert excinfo.value.code == "invalid_event_order"


def test_torn_stream_tail_is_not_repaired(tmp_path):
    _db, _config_, run_dir = _run(tmp_path)
    path = run_dir / "archive_events.jsonl"
    payload = path.read_bytes()
    path.write_bytes(payload[:-1])

    with pytest.raises(ArchiveEventReplayError) as excinfo:
        load_archive_event_records(path)
    assert excinfo.value.code == "event_stream_unreadable"
    assert path.read_bytes() == payload[:-1]


def test_program_snapshots_must_be_keyed_by_id(tmp_path):
    _db, config, run_dir = _run(tmp_path)
    programs = _programs(run_dir)
    key = next(iter(programs))
    programs["wrong-key"] = programs.pop(key)

    with pytest.raises(ArchiveEventReplayError) as excinfo:
        _engine(config).replay(_records(run_dir), programs)
    assert excinfo.value.code == "invalid_program_snapshots"
