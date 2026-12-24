import json
import os
from dataclasses import replace
from types import SimpleNamespace

import pytest

import libreevolve.core.artifact_source_identity as source_identity
import libreevolve.core.evaluator as evaluator


def _collect(
    root,
    artifact_dir,
    *,
    max_files=20,
    max_bytes=1_000_000,
    redact_secrets=True,
):
    return evaluator._collect_evaluator_artifacts(
        root,
        artifact_dir,
        include=["**/*"],
        exclude=[],
        max_files=max_files,
        max_bytes=max_bytes,
        redact_secrets=redact_secrets,
        stage_context={"name": "validate", "sample_index": 0, "attempt": 0},
    )


def test_collection_retains_verified_source_identity_and_no_absolute_paths(tmp_path):
    candidate = tmp_path / "candidate"
    candidate.mkdir()
    (candidate / "report.txt").write_text("report", encoding="utf-8")

    metadata = _collect(candidate, tmp_path / "artifacts")

    assert [record["path"] for record in metadata["files"]] == ["report.txt"]
    record = metadata["files"][0]
    assert record["source_identity_status"] == "verified"
    assert record["shared_file"] is False
    assert record["source_identity"]["status"] == "verified"
    assert record["source_identity"]["identity_verified"] is True
    assert record["source_bytes"] == len(b"report")
    identity = record["source_identity"]
    assert identity["pre"]["inode"] == identity["post"]["inode"]
    assert identity["pre"]["size"] == identity["post"]["size"]
    assert identity["pre"]["mtime_ns"] == identity["post"]["mtime_ns"]
    assert identity["checks"]["file_id_unchanged"] is True
    assert identity["checks"]["size_unchanged"] is True
    assert identity["checks"]["mtime_unchanged"] is True
    serialized = json.dumps(metadata, sort_keys=True)
    assert str(candidate) not in serialized
    assert str(tmp_path) not in serialized


def test_collection_retains_hardlink_as_shared_file(tmp_path):
    candidate = tmp_path / "candidate"
    candidate.mkdir()
    source = candidate / "source.txt"
    source.write_text("shared", encoding="utf-8")
    try:
        (candidate / "alias.txt").hardlink_to(source)
    except (NotImplementedError, OSError) as exc:
        pytest.skip(f"hard links unavailable: {exc}")

    metadata = _collect(candidate, tmp_path / "artifacts")

    records = {record["path"]: record for record in metadata["files"]}
    assert sorted(records) == ["alias.txt", "source.txt"]
    for record in records.values():
        assert record["shared_file"] is True
        assert record["source_identity_status"] == "shared_file"
        assert record["source_identity"]["shared_file"] is True


def test_collection_rejects_links_before_reading(tmp_path):
    candidate = tmp_path / "candidate"
    candidate.mkdir()
    outside = tmp_path / "outside.txt"
    outside.write_text("outside", encoding="utf-8")
    try:
        (candidate / "linked.txt").symlink_to(outside)
    except (NotImplementedError, OSError) as exc:
        pytest.skip(f"symlinks unavailable: {exc}")

    metadata = _collect(candidate, tmp_path / "artifacts")

    assert metadata["files"] == []
    assert {"path": "linked.txt", "reason": "link_not_followed"} in metadata[
        "skipped"
    ]
    assert not list((tmp_path / "artifacts").rglob("linked.txt"))


@pytest.mark.parametrize("mutation", ["replacement", "truncation", "growth"])
def test_collection_rejects_real_source_drift_before_retention(
    monkeypatch, tmp_path, mutation
):
    candidate = tmp_path / "candidate"
    candidate.mkdir()
    source = candidate / "report.txt"
    source.write_bytes(b"original")
    original_read = evaluator.read_selected_artifact

    def mutate_then_read(selection, *, max_bytes):
        if mutation == "replacement":
            replacement = candidate / "replacement.tmp"
            replacement.write_bytes(b"replacement")
            os.replace(replacement, source)
        elif mutation == "truncation":
            source.write_bytes(b"x")
        else:
            source.write_bytes(b"expanded-content")
        return original_read(selection, max_bytes=max_bytes)

    monkeypatch.setattr(evaluator, "read_selected_artifact", mutate_then_read)
    metadata = _collect(candidate, tmp_path / "artifacts", max_bytes=100)

    assert metadata["files"] == []
    skip = metadata["skipped"][0]
    assert skip["source_identity_status"] in {
        "source_identity_drift",
        "link_rejected",
    }
    assert skip["source_identity"]["identity_verified"] is False
    assert not list((tmp_path / "artifacts").rglob("report.txt"))
    serialized = json.dumps(skip, sort_keys=True)
    assert str(candidate) not in serialized


def test_collection_rejects_regular_file_to_symlink_replacement(
    monkeypatch, tmp_path
):
    candidate = tmp_path / "candidate"
    candidate.mkdir()
    source = candidate / "report.txt"
    source.write_text("original", encoding="utf-8")
    outside = tmp_path / "outside.txt"
    outside.write_text("outside", encoding="utf-8")
    original_read = evaluator.read_selected_artifact

    def replace_with_link_then_read(selection, *, max_bytes):
        source.unlink()
        try:
            source.symlink_to(outside)
        except OSError as exc:
            pytest.skip(f"symlinks unavailable: {exc}")
        return original_read(selection, max_bytes=max_bytes)

    monkeypatch.setattr(
        evaluator, "read_selected_artifact", replace_with_link_then_read
    )
    metadata = _collect(candidate, tmp_path / "artifacts")

    assert metadata["files"] == []
    skip = metadata["skipped"][0]
    assert skip["source_identity_status"] in {
        "source_identity_drift",
        "link_rejected",
        "platform_limited",
    }
    assert not list((tmp_path / "artifacts").rglob("report.txt"))


@pytest.mark.parametrize(
    "status",
    ["source_identity_drift", "platform_limited", "link_rejected", "read_error"],
)
def test_collection_discards_unverified_read_results(monkeypatch, tmp_path, status):
    candidate = tmp_path / "candidate"
    candidate.mkdir()
    (candidate / "report.txt").write_text("must not retain", encoding="utf-8")

    def fake_read(selection, *, max_bytes):
        return SimpleNamespace(
            ok=False,
            data=b"must not retain",
            status=status,
            reason=status,
            source_identity={
                "schema": source_identity.ARTIFACT_SOURCE_IDENTITY_SCHEMA,
                "status": status,
                "identity_verified": False,
            },
        )

    monkeypatch.setattr(evaluator, "read_selected_artifact", fake_read)
    metadata = _collect(candidate, tmp_path / "artifacts")

    assert metadata["files"] == []
    skip = metadata["skipped"][0]
    assert skip["source_identity_status"] == status
    assert skip["source_identity"]["status"] == status
    assert not list((tmp_path / "artifacts").rglob("report.txt"))


def test_collection_rejects_selection_with_missing_identity_fields(monkeypatch, tmp_path):
    candidate = tmp_path / "candidate"
    candidate.mkdir()
    (candidate / "report.txt").write_text("report", encoding="utf-8")
    selected, selection_skips = source_identity.select_artifact_sources(
        candidate, ["**/*"]
    )
    incomplete = replace(
        selected[0],
        selection_identity={"size": None, "regular_file": True},
    )
    monkeypatch.setattr(
        evaluator,
        "select_artifact_sources",
        lambda *args, **kwargs: ([incomplete], selection_skips),
    )

    metadata = _collect(candidate, tmp_path / "artifacts")

    assert metadata["files"] == []
    skip = metadata["skipped"][0]
    assert skip["reason"] == "source_identity_unavailable"
    assert skip["source_identity_status"] == "platform_limited"
    assert skip["source_identity"]["status"] == "platform_limited"
    assert str(candidate) not in json.dumps(metadata)


def test_collection_accounts_for_source_read_cap_when_configured_budget_is_larger(
    monkeypatch, tmp_path
):
    candidate = tmp_path / "candidate"
    candidate.mkdir()
    (candidate / "large.txt").write_text("12345", encoding="utf-8")
    monkeypatch.setattr(evaluator, "ARTIFACT_SOURCE_MAX_READ_BYTES", 4)

    metadata = _collect(candidate, tmp_path / "artifacts", max_bytes=10)

    assert metadata["source_read_max_bytes"] == 4
    assert metadata["source_read_cap_bytes"] == 4
    assert metadata["source_read_cap_applied"] is True
    assert metadata["source_read_cap_policy"] == (
        "artifact_source_identity_max_read_bytes_v1"
    )
    assert metadata["files"] == []
    skip = metadata["skipped"][0]
    assert skip["source_identity_status"] == "budget_exceeded"
    assert skip["source_identity"]["status"] == "budget_exceeded"


def test_collection_redacts_after_verified_read_and_records_identity(tmp_path):
    candidate = tmp_path / "candidate"
    candidate.mkdir()
    token = "sk-" + "proj-" + "artifactidentity1234567890"
    (candidate / "secret.txt").write_text(f"token={token}", encoding="utf-8")

    metadata = _collect(candidate, tmp_path / "artifacts")

    record = metadata["files"][0]
    stored = (tmp_path / record["artifact_path"]).read_text(encoding="utf-8")
    assert token not in stored
    assert stored == "token=[REDACTED]"
    assert record["source_identity_status"] == "verified"
    assert record["source_bytes"] > record["bytes"]


def test_collection_can_disable_redaction_without_losing_identity(tmp_path):
    candidate = tmp_path / "candidate"
    candidate.mkdir()
    token = "sk-" + "proj-" + "artifactidentityraw1234567890"
    (candidate / "secret.txt").write_text(f"token={token}", encoding="utf-8")

    metadata = _collect(
        candidate,
        tmp_path / "artifacts",
        redact_secrets=False,
    )

    record = metadata["files"][0]
    stored = (tmp_path / record["artifact_path"]).read_text(encoding="utf-8")
    assert stored == f"token={token}"
    assert record["redaction_status"] == "disabled"
    assert record["source_identity_status"] == "verified"
    assert record["source_identity"]["identity_verified"] is True
