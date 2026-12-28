import json
import subprocess

import pytest

from libreevolve.core.best_artifacts import (
    BestArtifactExportError,
    BestArtifactExportStatusError,
    require_completed_best_artifact_export,
)


def write_manifest(run_dir, manifest):
    (run_dir / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")


def snapshot(run_dir):
    return {
        path.relative_to(run_dir).as_posix(): path.read_bytes()
        for path in run_dir.rglob("*")
        if path.is_file()
    }


@pytest.mark.parametrize(
    "manifest",
    [
        {},
        {"runtime": None},
        {"runtime": []},
        {"runtime": {}},
        {"runtime": {"best_artifact_export": None}},
        {"runtime": {"best_artifact_export": []}},
        {"runtime": {"best_artifact_export": "completed"}},
        {"runtime": {"best_artifact_export": {}}},
        *[
            {"runtime": {"best_artifact_export": {"status": status}}}
            for status in (
                None, [], ["completed"], {}, {"value": "completed"}, 1,
                "pending", "COMPLETED",
            )
        ],
    ],
)
def test_unfinished_or_malformed_record_is_stable_and_read_only(tmp_path, manifest):
    write_manifest(tmp_path, manifest)
    before = snapshot(tmp_path)
    with pytest.raises(BestArtifactExportStatusError) as caught:
        require_completed_best_artifact_export(tmp_path)
    assert isinstance(caught.value, BestArtifactExportError)
    assert caught.value.reason == "export_not_finalized"
    assert "not finalized" in str(caught.value)
    record = manifest.get("runtime")
    record = record.get("best_artifact_export") if isinstance(record, dict) else None
    assert caught.value.record == (record if isinstance(record, dict) else {})
    assert snapshot(tmp_path) == before


def test_missing_manifest(tmp_path):
    with pytest.raises(BestArtifactExportStatusError) as caught:
        require_completed_best_artifact_export(tmp_path)
    assert caught.value.reason == "manifest_missing"
    assert snapshot(tmp_path) == {}


@pytest.mark.parametrize("contents", ["{", "[]", '{"runtime": {}, "runtime": {}}'])
def test_unreadable_manifest(tmp_path, contents):
    (tmp_path / "manifest.json").write_text(contents, encoding="utf-8")
    before = snapshot(tmp_path)
    with pytest.raises(BestArtifactExportStatusError) as caught:
        require_completed_best_artifact_export(tmp_path)
    assert caught.value.reason == "manifest_unreadable"
    assert "manifest read failed" in str(caught.value)
    assert snapshot(tmp_path) == before


def test_reported_failure_is_redacted_and_bounded(tmp_path):
    error = "token=examplecredential " + "x" * 2000
    record = {"status": "failed", "error_type": "OSError", "error": error}
    write_manifest(tmp_path, {"runtime": {"best_artifact_export": record}})
    before = snapshot(tmp_path)
    with pytest.raises(BestArtifactExportStatusError) as caught:
        require_completed_best_artifact_export(tmp_path)
    assert caught.value.reason == "export_failed"
    assert caught.value.record == record
    for text in (str(caught.value), caught.value.original_error):
        assert "examplecredential" not in text
        assert "[REDACTED]" in text
        assert "<truncated>" in text
        assert len(text) <= 1014
    assert snapshot(tmp_path) == before


def test_completed_record_returns_evidence_without_writes_or_execution(tmp_path, monkeypatch):
    record = {
        "status": "completed",
        "paths": {"best_workspace": {"sha256": "evidence"}},
        "extra": [1, 2],
    }
    write_manifest(tmp_path, {"runtime": {"best_artifact_export": record}})
    workspace = tmp_path / "best_workspace"
    workspace.mkdir()
    (workspace / "candidate.py").write_text("raise RuntimeError('executed')\n", encoding="utf-8")
    before = snapshot(tmp_path)

    def no_process(*args, **kwargs):
        pytest.fail("status check attempted to execute a process")

    monkeypatch.setattr(subprocess, "Popen", no_process)
    assert require_completed_best_artifact_export(tmp_path) == record
    assert snapshot(tmp_path) == before
