"""Archive replay rejects numbers outside floating-point range without side effects."""

import copy
import json
from pathlib import Path

import pytest

import libreevolve.core.archive_event_replay as replay
from libreevolve.core.config import Config
from libreevolve.core.database import ProgramDatabase
from libreevolve.population.program import Program


@pytest.fixture
def run(tmp_path):
    config = Config(log_dir=str(tmp_path), problem_name="numeric", n_islands=1)
    db = ProgramDatabase(config, objective_schema={
        "metrics": [{"name": "score", "direction": "maximize", "primary": True,
                     "bounds": [0.0, 1.0]}],
        "primary_metric": "score", "primary_bounds": [0.0, 1.0], "metric_count": 1,
    })
    for index in range(2):
        program = Program(
            id=f"candidate-{index}", code=f"x = {index}\n", fitness=0.5 + index / 10,
            generation=1, evaluation={"is_valid": True}, metrics={"score": 0.5 + index / 10},
        )
        db.admit(program)
        db.log(program)
    rejected = Program(
        id="rejected", code="x = -1\n", fitness=0.1, generation=1,
        evaluation={"is_valid": True}, metrics={"score": 0.1},
    )
    db.admit(rejected, threshold=0.5)
    db.log(rejected)
    path = Path(config.log_dir) / config.problem_name
    return config, db, path


@pytest.mark.parametrize("field", ["threshold", "selection_score", "descriptors"])
@pytest.mark.parametrize("sign", [1, -1])
@pytest.mark.parametrize("file_backed", [False, True])
def test_out_of_range_admission_numbers_fail_before_model(run, monkeypatch, field, sign, file_backed):
    config, _db, path = run
    events = path / "archive_events.jsonl"
    history = path / "history.jsonl"
    rows = replay.load_archive_event_records(events)
    index = 1
    if field == "descriptors":
        assert rows[index][field]
        key = next(iter(rows[index][field]))
        rows[index][field][key] = sign * 10**400
    else:
        rows[index][field] = sign * 10**400
    events.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")
    before = {p: p.read_bytes() for p in (events, history)}
    original_rows = copy.deepcopy(rows)

    def no_model(*args, **kwargs):
        pytest.fail("invalid event reached model construction")

    monkeypatch.setattr(replay, "IslandModel", no_model)
    with pytest.raises(replay.ArchiveEventReplayError) as excinfo:
        if file_backed:
            replay.ArchiveEventReplayEngine(config, metric_order=["score"]).replay_paths(events, history)
        else:
            replay.validate_archive_event_stream(rows)
    assert excinfo.value.code == "invalid_event_row"
    assert excinfo.value.event_index == index
    assert field in str(excinfo.value)
    assert rows == original_rows
    assert {p: p.read_bytes() for p in before} == before


def test_finite_rows_and_nullable_rejection_score_replay(run):
    config, db, path = run
    events = path / "archive_events.jsonl"
    history = path / "history.jsonl"
    rows = replay.load_archive_event_records(events)
    rows[-1]["selection_score"] = None
    events.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")
    before = {p: p.read_bytes() for p in (events, history)}
    assert replay.validate_archive_event_stream(rows) == rows
    result = replay.ArchiveEventReplayEngine(config, metric_order=["score"]).replay_paths(
        events, history, expected_state=db.archive_state_snapshot(),
        admission_stream_commitment=replay.build_admission_stream_commitment(rows),
    )
    assert result["status"] == "verified"
    assert result["unverified_rejection_count"] == 0
    assert {p: p.read_bytes() for p in before} == before


@pytest.mark.parametrize("sign", [1, -1])
def test_out_of_range_pre_archive_fitness_is_non_finite(run, sign):
    config, _db, path = run
    rows = replay.load_archive_event_records(path / "archive_events.jsonl")
    programs = replay.load_history_program_snapshots(path / "history.jsonl")
    programs["rejected"].fitness = sign * 10**400
    rows[-1]["reason"] = "non_finite_fitness"
    result = replay.ArchiveEventReplayEngine(config, metric_order=["score"]).replay(rows, programs)
    assert result["unverified_rejection_count"] == 0
    rows[-1]["reason"] = "below_threshold"
    with pytest.raises(replay.ArchiveEventReplayMismatchError) as excinfo:
        replay.ArchiveEventReplayEngine(config, metric_order=["score"]).replay(rows, programs)
    assert excinfo.value.code == "admission_outcome_mismatch"
    assert excinfo.value.event_index == 2
    assert excinfo.value.details["expected"] == "non_finite_fitness"
