from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
from types import SimpleNamespace
from unittest.mock import Mock, call

import pytest

from libreevolve.core import artifact_source_identity as source_identity
from libreevolve.problems.abstractions import (
    ArtifactIdentity,
    ConstructorRole,
    bytes_sha256,
)


def _one_selection(root: Path):
    selected, skipped = source_identity.select_artifact_sources(root, ["**/*"])
    assert not skipped
    assert len(selected) == 1
    return selected[0]


def test_unchanged_file_has_verified_handle_identity(tmp_path: Path) -> None:
    path = tmp_path / "report.txt"
    path.write_bytes(b"stable")

    selection = _one_selection(tmp_path)
    result = source_identity.read_selected_artifact(selection, max_bytes=100)

    if not source_identity.platform_capabilities()["secure_relative_open"]:
        assert result.status == source_identity.SOURCE_STATUS_PLATFORM_LIMITED
        assert result.data is None
        return

    assert result.status == source_identity.SOURCE_STATUS_VERIFIED
    assert result.data == b"stable"
    identity = result.source_identity
    assert identity["pre"] == identity["selection"]
    assert identity["post"] == identity["post_read"]
    assert identity["checks"]["file_id_unchanged"] is True
    assert identity["checks"]["size_unchanged"] is True
    assert identity["checks"]["mtime_unchanged"] is True
    assert result.to_metadata()["source_bytes"] == len(result.data)
    assert str(tmp_path) not in json.dumps(result.to_metadata())


@pytest.mark.parametrize(
    "replacement",
    [b"replacement-data", b"replacement", b"A", b"expanded"],
)
def test_changed_file_before_open_is_rejected(tmp_path: Path, replacement: bytes) -> None:
    path = tmp_path / "report.txt"
    path.write_bytes(b"original-content")
    selection = _one_selection(tmp_path)

    replacement_path = tmp_path / "replacement.tmp"
    replacement_path.write_bytes(replacement)
    os.replace(replacement_path, path)
    result = source_identity.read_selected_artifact(selection, max_bytes=100)

    if not source_identity.platform_capabilities()["secure_relative_open"]:
        assert result.status == source_identity.SOURCE_STATUS_PLATFORM_LIMITED
        return
    assert result.status == source_identity.SOURCE_STATUS_IDENTITY_DRIFT
    assert result.data is None
    checks = result.source_identity["checks"]
    assert any(
        checks[name] is False
        for name in (
            "file_id_unchanged",
            "size_unchanged",
            "mtime_unchanged",
            "ctime_unchanged",
        )
    )


@pytest.mark.parametrize("replacement", [b"A", b"expanded-content-that-is-longer"])
def test_mutation_between_open_and_read_is_rejected(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    replacement: bytes,
) -> None:
    path = tmp_path / "report.txt"
    path.write_bytes(b"original-content")
    selection = _one_selection(tmp_path)
    if os.name == "nt":
        original_read = source_identity._windows_read_handle

        def mutate_then_read(handle: object, size: int) -> bytes:
            path.write_bytes(replacement)
            return original_read(handle, size)

        monkeypatch.setattr(source_identity, "_windows_read_handle", mutate_then_read)
    else:
        original_read = source_identity.os.read

        def mutate_then_read(fd: int, size: int) -> bytes:
            path.write_bytes(replacement)
            return original_read(fd, size)

        monkeypatch.setattr(source_identity.os, "read", mutate_then_read)
    result = source_identity.read_selected_artifact(selection, max_bytes=100)

    if not source_identity.platform_capabilities()["secure_relative_open"]:
        assert result.status == source_identity.SOURCE_STATUS_PLATFORM_LIMITED
        return
    assert result.status == source_identity.SOURCE_STATUS_IDENTITY_DRIFT
    assert result.data is None
    checks = result.source_identity["checks"]
    assert any(
        checks[name] is False
        for name in ("size_unchanged", "mtime_unchanged", "read_length_matches_size")
    )


def test_regular_file_to_symlink_is_rejected(tmp_path: Path) -> None:
    path = tmp_path / "report.txt"
    outside = tmp_path.parent / "artifact-source-identity-outside.txt"
    path.write_bytes(b"inside")
    outside.write_bytes(b"outside")
    try:
        selection = _one_selection(tmp_path)
        path.unlink()
        try:
            path.symlink_to(outside)
        except (NotImplementedError, OSError):
            pytest.skip("symlink creation is unavailable")

        result = source_identity.read_selected_artifact(selection, max_bytes=100)
        if not source_identity.platform_capabilities()["secure_relative_open"]:
            assert result.status == source_identity.SOURCE_STATUS_PLATFORM_LIMITED
            return
        assert result.status in {
            source_identity.SOURCE_STATUS_LINK_REJECTED,
            source_identity.SOURCE_STATUS_IDENTITY_DRIFT,
        }
        assert result.data is None
        assert result.source_identity.get("error", {}).get("errno") != 0
    finally:
        outside.unlink(missing_ok=True)


def test_windows_selection_distinguishes_directories_links_and_file_errors(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    (tmp_path / "outputs").mkdir()
    (tmp_path / "junction").mkdir()
    (tmp_path / "junction" / "unseen.txt").touch()
    (tmp_path / "report.txt").touch()
    (tmp_path / "unreadable.txt").touch()
    directory_flag = source_identity._WINDOWS_FILE_ATTRIBUTE_DIRECTORY
    attributes = {
        "outputs": directory_flag,
        "junction": directory_flag | source_identity._WINDOWS_FILE_ATTRIBUTE_REPARSE_POINT,
        "report.txt": 0,
        "unreadable.txt": 0,
    }

    def snapshot(path: Path, *, directory: bool) -> dict[str, bool]:
        if directory:
            return {"directory": True}
        if path.name == "report.txt":
            return {"regular_file": True}
        # A file-only CreateFileW open would also fail for a directory.
        raise PermissionError

    scandir = Mock(wraps=os.scandir)
    monkeypatch.setattr(source_identity, "os", SimpleNamespace(name="nt", scandir=scandir))
    monkeypatch.setattr(
        source_identity, "_windows_path_attributes", lambda path: attributes[path.name]
    )
    monkeypatch.setattr(source_identity, "_windows_snapshot_path", snapshot)

    selected, skipped = source_identity.select_artifact_sources(tmp_path, ["*"], max_entries=4)

    root = tmp_path.resolve()
    assert scandir.call_args_list == [call(root), call(root / "outputs")]
    assert [item.relative_path for item in selected] == ["report.txt"]
    assert {item["path"]: item["reason"] for item in skipped} == {
        "outputs": "not_file",
        "junction": "link_not_followed",
        "unreadable.txt": "stat_error",
    }


@pytest.mark.skipif(os.name != "nt", reason="Windows reparse-point test")
def test_windows_junction_is_not_selected(tmp_path: Path) -> None:
    target = tmp_path / "target"
    target.mkdir()
    junction = tmp_path / "junction"
    completed = subprocess.run(
        ["cmd.exe", "/c", "mklink", "/J", str(junction), str(target)],
        capture_output=True,
        text=True,
        check=False,
    )
    if completed.returncode != 0 or not junction.exists():
        pytest.skip("junction creation is unavailable")

    selected, skipped = source_identity.select_artifact_sources(tmp_path, ["junction"])

    assert selected == []
    assert {record["reason"] for record in skipped} == {"link_not_followed"}


@pytest.mark.skipif(os.name != "nt", reason="Windows reparse-point test")
def test_windows_ancestor_junction_swap_is_rejected(tmp_path: Path) -> None:
    nested = tmp_path / "nested"
    nested.mkdir()
    source = nested / "report.txt"
    source.write_bytes(b"inside")
    selected, skipped = source_identity.select_artifact_sources(tmp_path, ["**/*.txt"])
    assert skipped == []
    assert len(selected) == 1
    selection = selected[0]
    outside = tmp_path.parent / "artifact-source-identity-junction-target"
    outside.mkdir()
    (outside / "report.txt").write_bytes(b"outside")
    moved = tmp_path / "nested-original"
    try:
        nested.rename(moved)
        completed = subprocess.run(
            ["cmd.exe", "/c", "mklink", "/J", str(nested), str(outside)],
            capture_output=True,
            text=True,
            check=False,
        )
        if completed.returncode != 0 or not nested.exists():
            pytest.skip("junction creation is unavailable")
        result = source_identity.read_selected_artifact(selection, max_bytes=100)
        assert result.status == source_identity.SOURCE_STATUS_LINK_REJECTED
        assert result.data is None
    finally:
        subprocess.run(["cmd.exe", "/c", "rmdir", str(nested)], check=False)
        moved.rename(nested)
        shutil.rmtree(outside, ignore_errors=True)


@pytest.mark.skipif(not hasattr(os, "link"), reason="hard links unavailable")
def test_hardlinks_are_explicitly_marked_shared(tmp_path: Path) -> None:
    first = tmp_path / "first.txt"
    alias = tmp_path / "alias.txt"
    first.write_bytes(b"shared")
    try:
        os.link(first, alias)
    except OSError:
        pytest.skip("hard links unavailable")

    for index in range(40):
        try:
            os.link(first, tmp_path / f"alias-{index:02d}.txt")
        except OSError:
            pytest.skip("hard links unavailable")

    selected, skipped = source_identity.select_artifact_sources(tmp_path, ["**/*"])
    assert not skipped
    assert len(selected) == 42
    assert all(item.shared_file for item in selected)
    assert all(item.shared_path_count == 42 for item in selected)
    assert all(item.shared_paths_omitted == 10 for item in selected)
    assert all(len(item.shared_paths) == 32 for item in selected)
    assert all(item.shared_paths == tuple(sorted(item.shared_paths)) for item in selected)

    results = [source_identity.read_selected_artifact(item, max_bytes=100) for item in selected]
    if source_identity.platform_capabilities()["secure_relative_open"]:
        assert {item.status for item in results} == {source_identity.SOURCE_STATUS_SHARED_FILE}


def test_budget_is_rejected_before_open(tmp_path: Path) -> None:
    path = tmp_path / "report.txt"
    path.write_bytes(b"too-large")
    selection = _one_selection(tmp_path)

    result = source_identity.read_selected_artifact(selection, max_bytes=1)

    assert result.status == source_identity.SOURCE_STATUS_BUDGET_EXCEEDED
    assert result.data is None
    assert result.source_identity["checks"]["size_within_budget"] is False


def test_missing_root_identity_fails_closed(tmp_path: Path) -> None:
    path = tmp_path / "report.txt"
    path.write_bytes(b"stable")
    selection = _one_selection(tmp_path)
    selection.root_identity["device"] = None

    result = source_identity.read_selected_artifact(selection, max_bytes=100)

    assert result.status == source_identity.SOURCE_STATUS_PLATFORM_LIMITED
    assert result.data is None
    assert result.ok is False
    assert "root_device" in result.source_identity["missing_identity_fields"]


def test_missing_ancestor_identity_fails_closed(tmp_path: Path) -> None:
    nested = tmp_path / "nested"
    nested.mkdir()
    path = nested / "report.txt"
    path.write_bytes(b"stable")
    selected, skipped = source_identity.select_artifact_sources(tmp_path, ["**/*.txt"])
    assert len(selected) == 1
    assert skipped == []
    selection = selected[0]
    _, identity = selection.ancestor_identities[0]
    identity["inode"] = None

    result = source_identity.read_selected_artifact(selection, max_bytes=100)

    assert result.status == source_identity.SOURCE_STATUS_PLATFORM_LIMITED
    assert result.data is None
    assert result.ok is False
    assert "ancestor_0_inode" in result.source_identity["missing_identity_fields"]


def test_read_limit_is_finite(tmp_path: Path) -> None:
    path = tmp_path / "report.txt"
    path.write_bytes(b"stable")
    selection = _one_selection(tmp_path)

    with pytest.raises(ValueError):
        source_identity.read_selected_artifact(
            selection,
            max_bytes=source_identity.MAX_READ_BYTES + 1,
        )


def test_selection_entry_limit_is_bounded(tmp_path: Path) -> None:
    (tmp_path / "a.txt").write_bytes(b"a")
    (tmp_path / "b.txt").write_bytes(b"b")

    selected, skipped = source_identity.select_artifact_sources(
        tmp_path,
        ["*.txt"],
        max_entries=1,
    )

    assert selected == []
    assert skipped == [
        {"path": "<selection>", "reason": "selection_entries", "entries": 1}
    ]


def test_selection_rejects_unsafe_patterns(tmp_path: Path) -> None:
    with pytest.raises(ValueError):
        source_identity.select_artifact_sources(tmp_path, ["../*"])
    with pytest.raises(ValueError):
        source_identity.select_artifact_sources(tmp_path, ["C:/secret/*"])
    with pytest.raises(ValueError):
        source_identity.select_artifact_sources(tmp_path, ["report\\*.txt"])


def _secure_open_or_skip() -> None:
    if not source_identity.platform_capabilities()["secure_relative_open"]:
        pytest.skip("secure relative open unavailable on this platform")


def test_verified_read_records_canonical_content_digest(tmp_path: Path) -> None:
    _secure_open_or_skip()
    (tmp_path / "report.txt").write_bytes(b"stable")
    selection = _one_selection(tmp_path)

    result = source_identity.read_selected_artifact(selection, max_bytes=100)

    assert result.ok is True
    assert result.content_sha256 == hashlib.sha256(b"stable").hexdigest()
    assert result.to_metadata()["source_sha256"] == result.content_sha256
    identity = result.artifact_identity("report")
    assert identity.sha256 == result.content_sha256
    assert identity.role is ConstructorRole.RAW
    identity.verify_bytes(b"stable")


def test_expected_digest_match_is_verified(tmp_path: Path) -> None:
    _secure_open_or_skip()
    (tmp_path / "report.txt").write_bytes(b"stable")
    selection = _one_selection(tmp_path)

    result = source_identity.read_selected_artifact(
        selection,
        max_bytes=100,
        expected_sha256=bytes_sha256(b"stable"),
    )

    assert result.status == source_identity.SOURCE_STATUS_VERIFIED
    assert result.data == b"stable"
    assert result.source_identity["checks"]["digest_matches"] is True


def test_expected_digest_mismatch_discards_bytes(tmp_path: Path) -> None:
    _secure_open_or_skip()
    (tmp_path / "report.txt").write_bytes(b"stable")
    selection = _one_selection(tmp_path)

    result = source_identity.read_selected_artifact(
        selection,
        max_bytes=100,
        expected_sha256=bytes_sha256(b"other"),
    )

    assert result.status == source_identity.SOURCE_STATUS_DIGEST_MISMATCH
    assert result.ok is False
    assert result.data is None
    assert result.content_sha256 is None
    assert result.reason == "source_digest_mismatch"
    assert result.source_identity["identity_verified"] is False
    assert result.source_identity["checks"]["digest_matches"] is False
    assert "source_sha256" not in result.to_metadata()
    with pytest.raises(ValueError):
        result.artifact_identity("report")


@pytest.mark.parametrize(
    "digest",
    [
        hashlib.sha256(b"stable").hexdigest().upper(),
        "sha256:" + hashlib.sha256(b"stable").hexdigest(),
        hashlib.sha256(b"stable").hexdigest()[:63],
        " " + hashlib.sha256(b"stable").hexdigest(),
        "",
        123,
    ],
)
def test_non_canonical_expected_digest_is_rejected(
    tmp_path: Path, digest: object
) -> None:
    (tmp_path / "report.txt").write_bytes(b"stable")
    selection = _one_selection(tmp_path)

    with pytest.raises(ValueError, match="lowercase 64-character"):
        source_identity.read_selected_artifact(
            selection,
            max_bytes=100,
            expected_sha256=digest,  # type: ignore[arg-type]
        )


def test_canonical_sha256_agrees_with_artifact_identity() -> None:
    digest = bytes_sha256(b"payload")
    assert source_identity.canonical_sha256(digest) == digest
    assert ArtifactIdentity("payload", digest, ConstructorRole.RAW).sha256 == digest
    with pytest.raises(ValueError):
        source_identity.canonical_sha256(digest.upper())


def test_unverified_result_has_no_artifact_identity(tmp_path: Path) -> None:
    (tmp_path / "report.txt").write_bytes(b"too-large")
    selection = _one_selection(tmp_path)

    result = source_identity.read_selected_artifact(selection, max_bytes=1)

    assert result.status == source_identity.SOURCE_STATUS_BUDGET_EXCEEDED
    assert result.content_sha256 is None
    with pytest.raises(ValueError):
        result.artifact_identity("report")


def test_capabilities_disclose_content_digest() -> None:
    capabilities = source_identity.platform_capabilities()
    assert capabilities["content_digest"] == "sha256"
    assert capabilities["max_read_bytes"] == source_identity.MAX_READ_BYTES


@pytest.mark.parametrize(
    ("path", "pattern", "expected"),
    [
        ("a/b/c.txt", "**/a/**/c.*", True),
        ("a/c.txt", "**/a/**/c.*", True),
        ("a/b/c.txt", "a/**/**/d.*", False),
        ("a", "**/**", True),
        ("a/b", "a/*", True),
        ("a/b/c", "a/*", False),
    ],
)
def test_glob_segment_matching(path: str, pattern: str, expected: bool) -> None:
    assert source_identity._glob_matches(path, pattern) is expected


def test_glob_matching_deep_paths_and_patterns_without_recursion() -> None:
    segments = ["a"] * 1200
    assert source_identity._glob_matches("/".join(segments), "**/a")
    assert source_identity._glob_matches("/".join(segments), "/".join(segments))
    assert not source_identity._glob_matches("/".join(segments), "**/b")
