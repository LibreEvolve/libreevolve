"""Offline recovery of a consistent run backup after archive stream damage."""

from __future__ import annotations

import hashlib
import json
import shutil
from pathlib import Path
from unittest.mock import patch

import pytest

import libreevolve.core.loop as loop_module
from libreevolve.core.archive_event_replay import (
    ArchiveEventReplayEngine,
    ArchiveEventReplayError,
    ArchiveEventReplayMismatchError,
)
from libreevolve.core.loop import evolve
from tests.core.test_loop_characterization import DIFF, _config, _FakeLLM, _problem


def _backup(run_dir: Path, destination: Path) -> None:
    destination.mkdir()
    for path in [run_dir / "manifest.json", *run_dir.glob("*.jsonl")]:
        shutil.copy2(path, destination / path.name)


def _bytes(directory: Path) -> dict[str, bytes]:
    return {path.name: path.read_bytes() for path in directory.iterdir() if path.is_file()}


def _digest(state: object) -> str:
    canonical = json.dumps(state, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def test_disk_backup_recovers_verified_archive_after_stream_damage(tmp_path):
    problem = _problem(tmp_path)
    older_config = _config(tmp_path, "older", max_generations=0, seed=1234)
    config = _config(tmp_path, "completed", max_generations=2, seed=1234)
    with patch.object(loop_module, "build_llm", return_value=_FakeLLM()):
        evolve(problem, older_config)
    with patch.object(
        loop_module, "build_llm",
        return_value=_FakeLLM(responses=(DIFF, "<<<SEARCH\nx=2\n===\nx=3\n>>>REPLACE")),
    ):
        evolve(problem, config)

    run_dir = Path(config.log_dir) / config.problem_name
    older_dir = Path(older_config.log_dir) / older_config.problem_name
    assert json.loads((run_dir / "manifest.json").read_text())["runtime"]["status"] == "completed"
    engine = ArchiveEventReplayEngine(config, metric_order=["score"])
    baseline = engine.replay_run_dir(run_dir)
    assert baseline["status"] == "verified"
    assert baseline["admission_event_count"] >= 3
    assert baseline["archive_state_match"] is True
    assert baseline["admission_stream_committed"] is True
    baseline_digest = _digest(baseline["archive_state"])

    backup = tmp_path / "backup"
    _backup(run_dir, backup)
    backup_bytes = _bytes(backup)
    assert {"manifest.json", "history.jsonl", "archive_events.jsonl"} <= backup_bytes.keys()
    assert backup_bytes == {name: (run_dir / name).read_bytes() for name in backup_bytes}

    event_bytes = backup_bytes["archive_events.jsonl"]
    lines = event_bytes.splitlines(keepends=True)
    assert len(lines) >= 3 and all(line.endswith(b"\n") for line in lines)
    damaged = {
        "torn": (b"".join(lines[:-1]) + lines[-1][: len(lines[-1]) // 2],
                 ArchiveEventReplayError, "event_stream_unreadable"),
        "truncated": (b"".join(lines[:-1]),
                      ArchiveEventReplayMismatchError, "admission_stream_mismatch"),
    }
    for name, (content, error_type, code) in damaged.items():
        destination = tmp_path / name
        shutil.copytree(backup, destination)
        (destination / "archive_events.jsonl").write_bytes(content)
        before = _bytes(destination)
        with pytest.raises(error_type) as error:
            engine.replay_run_dir(destination)
        assert error.value.code == code
        assert _bytes(destination) == before
        assert (destination / "archive_events.jsonl").read_bytes() == content

    mixed = tmp_path / "mixed"
    shutil.copytree(backup, mixed)
    shutil.copy2(older_dir / "manifest.json", mixed / "manifest.json")
    mixed_before = _bytes(mixed)
    with pytest.raises(ArchiveEventReplayMismatchError) as error:
        engine.replay_run_dir(mixed)
    assert error.value.code == "admission_stream_mismatch"
    assert _bytes(mixed) == mixed_before

    restored = tmp_path / "restored"
    shutil.copytree(backup, restored)
    replay = engine.replay_run_dir(restored)
    assert replay["status"] == "verified"
    assert _digest(replay["archive_state"]) == baseline_digest
    for key in ("admission_stream_commitment", "event_count", "admission_event_count",
                "migration_event_count", "migration_round_count", "empty_migration_round_count"):
        assert replay[key] == baseline[key]
    assert _bytes(restored) == backup_bytes == _bytes(backup)
    for name, (content, _, _) in damaged.items():
        assert (tmp_path / name / "archive_events.jsonl").read_bytes() == content
