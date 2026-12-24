"""Collector source identity survives program logging and history reload.

Offline only: the collector reads a fixed synthetic candidate directory and no
candidate program, validator or model request runs.
"""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from libreevolve.core import artifact_source_identity as source_identity
from libreevolve.core.config import Config
from libreevolve.core.database import (
    ProgramDatabase as _ProgramDatabase,
    _program_from_history_record,
)
from libreevolve.core.evaluator import _collect_evaluator_artifacts
from libreevolve.population.program import Program
from libreevolve.problems.abstractions import ArtifactIdentity, ConstructorRole


def _objective_schema() -> dict:
    return {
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


def _database(tmp_path: Path) -> _ProgramDatabase:
    return _ProgramDatabase(
        Config(log_dir=str(tmp_path / "run"), problem_name="artifact_identity"),
        objective_schema=_objective_schema(),
    )


def _history_records(db: _ProgramDatabase) -> list[dict]:
    lines = db._jsonl.read_text(encoding="utf-8").splitlines()
    return [json.loads(line) for line in lines if line.strip()]


def _collect(candidate_root: Path, artifact_dir: Path) -> dict:
    return _collect_evaluator_artifacts(
        candidate_root,
        artifact_dir,
        include=["**/*.txt"],
        exclude=[],
        max_files=10,
        max_bytes=1024,
        redact_secrets=True,
        stage_context={"name": "validate", "sample_index": 0, "attempt": 1},
    )


def test_logged_program_preserves_collector_source_identity(tmp_path: Path) -> None:
    if not source_identity.platform_capabilities()["secure_relative_open"]:
        pytest.skip("secure relative open unavailable on this platform")
    candidate_root = tmp_path / "candidate"
    source = candidate_root / "reports" / "result.txt"
    source.parent.mkdir(parents=True)
    fixture_value = "sk-" + "proj_" + "artifact_index_fixture_1234567890"
    source.write_text(f"ok=true token={fixture_value}\n", encoding="utf-8")
    artifact_dir = tmp_path / "artifacts" / "evaluator_artifacts"
    artifact_dir.mkdir(parents=True)

    artifacts = _collect(candidate_root, artifact_dir)
    assert len(artifacts["files"]) == 1
    collected = artifacts["files"][0]
    assert collected["source_identity_status"] == "verified"
    assert collected["shared_file"] is False

    program = Program(
        id="collector-artifact",
        code="x = 1\n",
        fitness=0.9,
        evaluation={"is_valid": True, "metadata": {"artifacts": artifacts}},
        metadata={"selection_score": 0.9},
    )
    db = _database(tmp_path)
    db.log(program)

    records = _history_records(db)
    assert len(records) == 1
    reloaded = _program_from_history_record(records[0], line_label="history[0]")
    logged = reloaded.evaluation["metadata"]["artifacts"]["files"][0]
    identity = logged["source_identity"]

    assert logged["path"] == "reports/result.txt"
    assert logged["source_identity_status"] == collected["source_identity_status"]
    assert logged["shared_file"] is collected["shared_file"]
    assert identity["schema"] == source_identity.ARTIFACT_SOURCE_IDENTITY_SCHEMA
    assert identity["identity_verified"] is True
    assert identity["checks"]["file_id_unchanged"] is True
    assert identity["checks"]["read_length_matches_size"] is True

    serialized = json.dumps(records, sort_keys=True)
    assert fixture_value not in serialized
    assert str(candidate_root) not in serialized
    assert str(tmp_path) not in serialized

    stored = (artifact_dir.parent / logged["artifact_path"]).read_bytes()
    assert fixture_value.encode() not in stored
    stored_identity = ArtifactIdentity(
        "result", logged["sha256"], ConstructorRole.RAW
    )
    stored_identity.verify_bytes(stored)
    with pytest.raises(ValueError, match="digest does not match"):
        stored_identity.verify_bytes(stored + b"tampered")


def test_logged_program_preserves_unverified_skip_without_payload(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    candidate_root = tmp_path / "candidate"
    candidate_root.mkdir()
    (candidate_root / "drift.txt").write_bytes(b"original")
    original_read = source_identity.read_selected_artifact

    def mutate_then_read(selection, *, max_bytes):
        (candidate_root / "drift.txt").write_bytes(b"x")
        return original_read(selection, max_bytes=max_bytes)

    import libreevolve.core.evaluator as evaluator

    monkeypatch.setattr(evaluator, "read_selected_artifact", mutate_then_read)
    artifact_dir = tmp_path / "artifacts" / "evaluator_artifacts"
    artifacts = _collect(candidate_root, artifact_dir)
    assert artifacts["files"] == []
    skip = artifacts["skipped"][0]
    assert skip["source_identity_status"] in {
        "source_identity_drift",
        "platform_limited",
    }

    db = _database(tmp_path)
    db.log(
        Program(
            id="collector-drift",
            code="x = 1\n",
            fitness=0.5,
            evaluation={"is_valid": True, "metadata": {"artifacts": artifacts}},
            metadata={"selection_score": 0.5},
        )
    )
    record = _history_records(db)[0]
    logged = record["evaluation"]["metadata"]["artifacts"]["skipped"][0]
    assert logged["path"] == "drift.txt"
    assert logged["source_identity_status"] == skip["source_identity_status"]
    assert logged["source_identity"]["identity_verified"] is False
    assert "source_sha256" not in json.dumps(record)
    assert str(candidate_root) not in json.dumps(record)
    assert not list(artifact_dir.rglob("drift.txt"))
