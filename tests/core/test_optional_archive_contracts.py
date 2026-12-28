"""Characterize optional fields written by the real history and admission writers."""

import base64
import hashlib
import json

import pytest

from libreevolve.core.archive_event_replay import (
    load_archive_event_records,
    load_history_program_snapshots,
)
from libreevolve.core.config import Config
from libreevolve.core.database import ProgramDatabase, _program_history_record
from libreevolve.population.program import ObjectiveScoreVector, Program


OBJECTIVES = {
    "metrics": [
        {
            "name": "score", "direction": "maximize", "primary": True,
            "bounds": [0.0, 1.0],
        },
        {
            "name": "cost", "direction": "minimize", "primary": False,
            "bounds": [0.0, 10.0],
        },
    ],
    "primary_metric": "score",
    "primary_bounds": [0.0, 1.0],
    "metric_count": 2,
}


def _rows(path):
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]


@pytest.mark.parametrize("with_static", [False, True])
@pytest.mark.parametrize("complete", [False, True])
def test_optional_history_and_admission_records(tmp_path, with_static, complete):
    raw = b"fictional asset\x00"
    static = {
        "path": "assets/example.bin",
        "kind": "binary",
        "sha256": hashlib.sha256(raw).hexdigest(),
        "bytes": len(raw),
        "source_kind": "unknown",
        "mutation_policy": "immutable",
        "content_b64": base64.b64encode(raw).decode("ascii"),
    }
    program = Program(
        id="fictional-1",
        code="def solve():\n    return 1\n",
        fitness=0.5,
        generation=1,
        metrics={"score": 0.5, **({"cost": 2.0} if complete else {})},
        evaluation={"is_valid": True},
        static_files=(static,) if with_static else (),
    )
    db = ProgramDatabase(
        Config(log_dir=str(tmp_path), problem_name="fictional"),
        objective_schema=OBJECTIVES,
    )
    admission = db.admit(program)
    db.log(program)
    run_dir = tmp_path / "fictional"
    history_path = run_dir / "history.jsonl"
    archive_path = run_dir / "archive_events.jsonl"
    history = _rows(history_path)[0]
    event = _rows(archive_path)[0]

    assert type(history["schema_version"]) is int
    assert history["schema_version"] == 1
    assert history["record_schema"] == "libreevolve.history.program.v1"
    assert type(event["schema_version"]) is int
    assert event["schema_version"] == 1
    assert event["record_schema"] == "libreevolve.archive_event.v1"
    assert event["event_type"] == "admission"
    if with_static:
        assert type(history["static_files"]) is list
        assert history["static_files"] == [static]
        assert {key: type(value) for key, value in history["static_files"][0].items()} == {
            "path": str, "kind": str, "sha256": str, "bytes": int,
            "source_kind": str, "mutation_policy": str, "content_b64": str,
        }
        assert "source_path" not in history["static_files"][0]
        assert "source_copy_path" not in history["static_files"][0]
    else:
        assert "static_files" not in history

    saved_admission = history["metadata"]["archive_admission"]
    if complete:
        scores = event["objective_scores"]
        assert {key: type(value) for key, value in scores.items()} == {
            "policy": str, "metric_order": list, "objectives": list,
        }
        assert scores["policy"] == "finite_raw_objective_vector_v1"
        assert scores["metric_order"] == ["score", "cost"]
        assert len(scores["objectives"]) == 2
        for entry in scores["objectives"]:
            assert {key: type(value) for key, value in entry.items()} == {
                "name": str, "direction": str, "value": float, "bounds": list,
                "normalized": float, "clamped": bool,
            }
            assert len(entry["bounds"]) == 2
            assert all(type(bound) is float for bound in entry["bounds"])
        assert [
            (entry["name"], entry["direction"], entry["value"])
            for entry in scores["objectives"]
        ] == [
            ("score", "maximize", 0.5), ("cost", "minimize", 2.0),
        ]
        assert ObjectiveScoreVector.from_record(scores).to_record() == scores
        assert saved_admission["objective_scores"] == scores
        assert "objective_scores_reason" not in event
        assert "objective_scores_reason" not in saved_admission
    else:
        assert "objective_scores" not in event
        assert event["objective_scores_reason"] == "incomplete_objective_vector"
        assert saved_admission["objective_scores"] is None
        assert saved_admission["objective_scores_reason"] == "incomplete_objective_vector"

    restored = load_history_program_snapshots(history_path)[program.id]
    assert _program_history_record(restored) == history
    assert load_archive_event_records(archive_path) == [event]

    # Saved JSONL rows must not follow later changes to either source or returned data.
    static["path"] = "changed.bin"
    program.metrics["score"] = 0.1
    if with_static:
        program.static_files[0]["path"] = "changed.bin"
    admission["objective_scores"] = {"changed": True}
    restored.metadata.clear()
    assert _rows(history_path) == [history]
    assert _rows(archive_path) == [event]
