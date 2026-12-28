"""Manifest evidence must be unambiguous before archive replay can verify it."""

import json

import pytest

from libreevolve.core.archive_event_replay import (
    ArchiveEventReplayEngine,
    ArchiveEventReplayError,
)
from libreevolve.core.config import Config
from libreevolve.core.database import ProgramDatabase
from libreevolve.population.program import Program


@pytest.fixture
def verified_run(tmp_path):
    config = Config(log_dir=str(tmp_path), problem_name="fictional", n_islands=1)
    db = ProgramDatabase(config, objective_schema={
        "metrics": [{"name": "score", "direction": "maximize", "primary": True,
                     "bounds": [0.0, 1.0]}],
        "primary_metric": "score", "primary_bounds": [0.0, 1.0], "metric_count": 1,
    })
    program = Program(
        id="candidate", code="x = 1\n", fitness=0.5, generation=1,
        evaluation={"is_valid": True}, metrics={"score": 0.5},
    )
    db.admit(program)
    db.log(program)
    run_dir = tmp_path / "fictional"
    history = {
        "archive_state": db.archive_state_snapshot(),
        "archive_admission_stream_commitment": db.admission_stream_commitment(),
    }
    manifest = {"runtime": {"history": history}}
    path = run_dir / "manifest.json"
    path.write_text(json.dumps(manifest), encoding="utf-8")
    engine = ArchiveEventReplayEngine(config, metric_order=["score"])
    assert engine.replay_run_dir(run_dir)["status"] == "verified"
    return engine, run_dir, manifest


@pytest.mark.parametrize("field", ["runtime", "history", "archive_state", "archive_admission_stream_commitment", "count", "unrelated"])
@pytest.mark.parametrize("correct_last", [False, True])
def test_duplicate_names_rejected_in_both_orders(verified_run, field, correct_last):
    engine, run_dir, manifest = verified_run
    history = manifest["runtime"]["history"]
    if field == "runtime":
        parent, value = manifest, manifest["runtime"]
    elif field == "history":
        parent, value = manifest["runtime"], history
    elif field in history:
        parent, value = history, history[field]
    elif field == "count":
        parent = history["archive_admission_stream_commitment"]
        value = parent[field]
    else:
        parent = manifest
        parent[field] = {"nested": 1}
        value = parent[field]
    # Inject literal duplicate keys after serialization so the parser sees both.
    token = json.dumps(field) + ": " + json.dumps(value)
    duplicate = json.dumps(field) + ": " + json.dumps("conflict")
    pair = duplicate + ", " + token if correct_last else token + ", " + duplicate
    raw = json.dumps(manifest)
    assert raw.count(token) == 1
    path = run_dir / "manifest.json"
    path.write_text(raw.replace(token, pair, 1), encoding="utf-8")
    before = {p.name: p.read_bytes() for p in run_dir.iterdir() if p.is_file()}
    with pytest.raises(ArchiveEventReplayError) as exc:
        engine.replay_run_dir(run_dir)
    assert exc.value.code == "manifest_unreadable"
    assert len(str(exc.value)) < 600
    assert before == {p.name: p.read_bytes() for p in run_dir.iterdir() if p.is_file()}


@pytest.mark.parametrize("bad", [None, [], "wrong", 1, True])
@pytest.mark.parametrize("container", ["manifest", "runtime", "history"])
def test_invalid_container_rejected(verified_run, container, bad):
    engine, run_dir, manifest = verified_run
    if container == "manifest":
        manifest = bad
    elif container == "runtime":
        manifest["runtime"] = bad
    else:
        manifest["runtime"]["history"] = bad
    (run_dir / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    with pytest.raises(ArchiveEventReplayError) as exc:
        engine.replay_run_dir(run_dir)
    assert exc.value.code == "manifest_unreadable"


@pytest.mark.parametrize("missing", ["file", "runtime", "history", "state", "commitment"])
def test_missing_evidence_is_diagnostic(verified_run, missing):
    engine, run_dir, manifest = verified_run
    path = run_dir / "manifest.json"
    if missing == "file":
        path.unlink()
    else:
        if missing == "runtime":
            del manifest["runtime"]
        elif missing == "history":
            del manifest["runtime"]["history"]
        elif missing == "state":
            del manifest["runtime"]["history"]["archive_state"]
        else:
            del manifest["runtime"]["history"]["archive_admission_stream_commitment"]
        path.write_text(json.dumps(manifest), encoding="utf-8")
    assert engine.replay_run_dir(run_dir)["status"] == "diagnostic"


def test_duplicate_key_diagnostic_is_bounded(verified_run):
    engine, run_dir, _ = verified_run
    name = "x" * 2000
    raw = "{" + json.dumps(name) + ": 1, " + json.dumps(name) + ": 2}"
    (run_dir / "manifest.json").write_text(raw, encoding="utf-8")
    with pytest.raises(ArchiveEventReplayError) as exc:
        engine.replay_run_dir(run_dir)
    assert exc.value.code == "manifest_unreadable"
    assert len(str(exc.value)) < 600


@pytest.mark.parametrize("raw", [b"{", b"\xff"])
def test_unreadable_manifest_rejected(verified_run, raw):
    engine, run_dir, _ = verified_run
    (run_dir / "manifest.json").write_bytes(raw)
    with pytest.raises(ArchiveEventReplayError) as exc:
        engine.replay_run_dir(run_dir)
    assert exc.value.code == "manifest_unreadable"
