"""Saved-run comparison is offline, read-only, and requires verified replay."""
import json
import shutil

import pytest

from libreevolve.tools.determinism_check import compare_saved_runs
from tests.core.test_deterministic_replay_ids import (
    DIFF,
    SECOND_DIFF,
    _config,
    _problem,
    _seeded_run,
)


@pytest.fixture(scope="module")
def seeded_pair(tmp_path_factory):
    root = tmp_path_factory.mktemp("seeded-pair")
    work = root / "work"
    problem = _problem(work)
    left = _seeded_run(work, problem, root / "left", (DIFF, SECOND_DIFF))
    right = _seeded_run(work, problem, root / "right", (DIFF, SECOND_DIFF))
    config = _config(work, "replay", max_generations=2, seed=1234)
    return left, right, config


@pytest.fixture
def pair(tmp_path, seeded_pair):
    left = tmp_path / "left"
    right = tmp_path / "right"
    shutil.copytree(seeded_pair[0], left)
    shutil.copytree(seeded_pair[1], right)
    return left, right, seeded_pair[2]


def _snapshot(*directories):
    return [{p.relative_to(root): p.read_bytes() for p in root.rglob("*") if p.is_file()}
            for root in directories]


def _compare(pair):
    left, right, config = pair
    return compare_saved_runs(left, right, config, perf_bounds=(0.0, 1.0), metric_order=["score"])


def test_matching_seeded_pair_is_verified_and_read_only(pair):
    before = _snapshot(*pair[:2])
    result = _compare(pair)
    assert result.ok
    assert result.left_replay.status == result.right_replay.status == "verified"
    assert not result.findings
    assert result.ignored_volatile
    assert _snapshot(*pair[:2]) == before


def test_changed_metric_has_typed_exact_path_without_values(pair):
    path = pair[1] / "history.jsonl"
    rows = [json.loads(line) for line in path.read_text().splitlines()]
    rows[0]["metrics"]["score"] = 987654.321
    path.write_text("".join(json.dumps(row) + "\n" for row in rows))
    before = _snapshot(*pair[:2])
    result = _compare(pair)
    assert not result.ok
    assert any(f.code == "content_drift" and f.artifact == "history.jsonl"
               and f.path == "/0/metrics/score" for f in result.findings)
    assert "987654.321" not in repr(result)
    assert _snapshot(*pair[:2]) == before


def test_identically_truncated_stream_fails_both_replays(pair):
    for directory in pair[:2]:
        path = directory / "archive_events.jsonl"
        lines = path.read_bytes().splitlines(keepends=True)
        assert lines
        path.write_bytes(b"".join(lines[:-1]))
    before = _snapshot(*pair[:2])
    result = _compare(pair)
    assert not result.ok
    assert result.left_replay.code == result.right_replay.code == "admission_stream_mismatch"
    assert _snapshot(*pair[:2]) == before


@pytest.mark.parametrize("missing_sides", [(0,), (0, 1)])
def test_missing_manifest_is_not_success(pair, missing_sides):
    for index in missing_sides:
        (pair[index] / "manifest.json").unlink()
    before = _snapshot(*pair[:2])
    result = _compare(pair)
    assert not result.ok
    for index in missing_sides:
        replay = (result.left_replay, result.right_replay)[index]
        assert replay.code == "manifest_unreadable"
    assert _snapshot(*pair[:2]) == before


def test_unreadable_stream_does_not_report_content_drift(pair):
    for directory in pair[:2]:
        (directory / "archive_events.jsonl").write_text('{"private": "raw-secret"')
    result = _compare(pair)
    assert not result.ok
    assert result.left_replay.code == result.right_replay.code == "event_stream_unreadable"
    assert any(f.code == "artifact_unreadable" and f.artifact == "archive_events.jsonl"
               for f in result.findings)
    assert not any(f.code == "content_drift" and f.artifact == "archive_events.jsonl"
                   for f in result.findings)
    assert "raw-secret" not in repr(result)


def test_identically_missing_commitment_is_unverified(pair):
    for directory in pair[:2]:
        path = directory / "manifest.json"
        manifest = json.loads(path.read_text())
        del manifest["runtime"]["history"]["archive_admission_stream_commitment"]
        path.write_text(json.dumps(manifest))
    result = _compare(pair)
    assert not result.ok
    assert result.left_replay.code == result.right_replay.code == "replay_unverified"


def test_replay_receives_requested_archive_parameters(pair, monkeypatch):
    import libreevolve.tools.determinism_check as module

    real_engine = module.ArchiveEventReplayEngine
    calls = []

    def make_engine(config, *, perf_bounds, metric_order):
        calls.append((config, perf_bounds, metric_order))
        return real_engine(config, perf_bounds=perf_bounds, metric_order=metric_order)

    monkeypatch.setattr(module, "ArchiveEventReplayEngine", make_engine)
    result = compare_saved_runs(pair[0], pair[1], pair[2],
                                perf_bounds=(0.0, 1.0), metric_order=["score"])
    assert result.ok
    assert calls == [(pair[2], (0.0, 1.0), ["score"])] * 2
