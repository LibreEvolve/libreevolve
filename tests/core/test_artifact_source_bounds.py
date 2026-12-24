"""Bounded synthetic regressions; no candidate programs or live services run."""
from contextlib import contextmanager
import os
from types import SimpleNamespace

import pytest

from libreevolve.core import artifact_source_identity as identity
from libreevolve.core import evaluator


@pytest.mark.parametrize("limit", [0, 1, 7])
def test_lazy_scanner_is_bounded_before_sorting(tmp_path, monkeypatch, limit):
    consumed = []
    closed = []

    @contextmanager
    def scanner(_directory):
        def entries():
            for index in range(limit + 2):
                consumed.append(index)
                assert len(consumed) <= limit + 1, "enumerated beyond cap + sentinel"
                yield SimpleNamespace(name=f"{index:03}.txt", path=str(tmp_path / f"{index:03}.txt"))
        try:
            yield entries()
        finally:
            closed.append(True)

    monkeypatch.setattr(identity.os, "scandir", scanner)
    selected, skipped = identity.select_artifact_sources(tmp_path, ["*"], max_entries=limit)
    assert selected == []
    assert skipped == [{"path": "<selection>", "reason": "selection_entries", "entries": limit}]
    assert len(consumed) == limit + 1
    assert closed == [True]


@pytest.mark.parametrize("limit", [0, 1, 2, 3])
def test_overflow_rejects_whole_tree_independent_of_creation_order(tmp_path, limit):
    for name in ["z.txt", "a.txt", "y.txt", "b.txt"]:
        (tmp_path / name).write_text(name)
    selected, skipped = identity.select_artifact_sources(tmp_path, ["*.txt"], max_entries=limit)
    assert selected == []
    assert skipped == [{"path": "<selection>", "reason": "selection_entries", "entries": limit}]


def test_entry_budget_is_global_and_counts_excluded_directories(tmp_path):
    (tmp_path / "a").mkdir()
    (tmp_path / "a" / "inside.txt").write_text("inside")
    (tmp_path / "z.txt").write_text("z")
    selected, skipped = identity.select_artifact_sources(tmp_path, ["*.txt"], max_entries=2)
    assert selected == []
    assert skipped[0]["reason"] == "selection_entries"
    selected, skipped = identity.select_artifact_sources(tmp_path, ["**/*.txt"], max_entries=3)
    assert [item.relative_path for item in selected] == ["a/inside.txt", "z.txt"]
    assert skipped == []


@pytest.mark.parametrize("limit", [0, 1, None])
def test_empty_tree_does_not_report_overflow(tmp_path, limit):
    assert identity.select_artifact_sources(tmp_path, ["*"], max_entries=limit) == ([], [])


@pytest.mark.skipif(os.name != "posix" or not hasattr(os, "mkfifo"), reason="POSIX FIFO")
def test_fifo_swap_is_nonblocking_and_never_published(tmp_path, monkeypatch):
    candidate = tmp_path / "candidate"
    candidate.mkdir()
    source = candidate / "report.txt"
    source.write_bytes(b"original")
    original_read = evaluator.read_selected_artifact
    original_open = os.open
    opened = []

    def checked_open(path, flags, *args, **kwargs):
        if path == "report.txt":
            # Fail BEFORE calling a blocking open on old implementations.
            assert flags & os.O_NONBLOCK, "FIFO acquisition must be nonblocking"
            opened.append(True)
        return original_open(path, flags, *args, **kwargs)

    def swap_then_read(selection, *, max_bytes):
        source.unlink()
        os.mkfifo(source)
        return original_read(selection, max_bytes=max_bytes)

    monkeypatch.setattr(identity.os, "open", checked_open)
    monkeypatch.setattr(evaluator, "read_selected_artifact", swap_then_read)
    artifacts = tmp_path / "artifacts"
    metadata = evaluator._collect_evaluator_artifacts(
        candidate, artifacts, include=["**/*"], exclude=[], max_files=10,
        max_bytes=100, redact_secrets=True, stage_context={"name": "test"},
    )
    assert opened == [True]
    assert metadata["files"] == []
    assert metadata["total_bytes"] == 0
    assert metadata["skipped"][0]["source_identity_status"] == "source_identity_drift"
    assert not artifacts.exists()


def test_iterative_walk_handles_deep_synthetic_tree(tmp_path, monkeypatch):
    depth = 1100
    calls = []

    @contextmanager
    def scanner(directory):
        level = len(directory.relative_to(tmp_path).parts)
        calls.append(level)
        if level < depth:
            yield iter([SimpleNamespace(
                name="a", path=str(directory / "a"),
                is_dir=lambda **kwargs: True,
            )])
        else:
            yield iter(())

    monkeypatch.setattr(identity.os, "scandir", scanner)
    paths = list(identity._iter_candidate_paths(tmp_path, depth))
    assert len(paths) == depth
    assert len(calls) == depth + 1


def test_native_capabilities_disclose_open_and_enumeration_policy():
    caps = identity.platform_capabilities()
    assert caps["nonblocking_file_open"] == bool(getattr(os, "O_NONBLOCK", 0))
    assert caps["selection_entry_limit_policy"] == "reject_whole_selection_on_overflow_v1"
    if os.name == "posix" and caps["secure_relative_open"]:
        assert caps["nonblocking_file_open"] is True


@pytest.mark.skipif(os.name != "posix" or not hasattr(os, "mkfifo"), reason="POSIX FIFO")
def test_native_fifo_swap_finishes_in_bounded_subprocess(tmp_path):
    import subprocess
    import sys
    import textwrap

    # The parent timeout bounds a regression even if nonblocking mode is lost.
    # This is a fixed collector-only fixture, not a candidate execution test.
    completed = subprocess.run(
        [sys.executable, "-c", textwrap.dedent('''
            import os, sys
            from pathlib import Path
            from libreevolve.core.artifact_source_identity import (
                select_artifact_sources, read_selected_artifact,
            )
            root = Path(sys.argv[1])
            path = root / "report.txt"
            path.write_bytes(b"original")
            selected, skipped = select_artifact_sources(root, ["*"])
            assert len(selected) == 1 and not skipped
            path.unlink()
            os.mkfifo(path)
            result = read_selected_artifact(selected[0], max_bytes=100)
            assert result.status == "source_identity_drift"
            assert result.data is None and not result.ok
        '''), str(tmp_path)],
        capture_output=True, text=True, timeout=10, check=False,
    )
    assert completed.returncode == 0, completed.stderr


def test_below_cap_preserves_depth_first_selection_order(tmp_path):
    (tmp_path / "a.txt").write_text("sibling")
    (tmp_path / "a").mkdir()
    (tmp_path / "a" / "report.txt").write_text("nested")
    selected, skipped = identity.select_artifact_sources(
        tmp_path, ["**/*.txt"], max_entries=3, max_files=1,
    )
    assert [item.relative_path for item in selected] == ["a/report.txt"]
    assert skipped == [{"path": "a.txt", "reason": "max_files"}]


@pytest.mark.parametrize("failure", ["enter", "iteration", "exit", "child", "entry_type"])
def test_scan_failure_rejects_whole_selection_with_sanitized_diagnostic(
    tmp_path, monkeypatch, failure,
):
    import errno

    (tmp_path / "a.txt").write_text("a")
    (tmp_path / "z.txt").write_text("z")
    (tmp_path / "child").mkdir()
    scanned = []
    closed = []

    def fail():
        raise OSError(errno.EIO, "private scanner details " + str(tmp_path))

    @contextmanager
    def scanner(directory):
        scanned.append(directory)
        if failure == "enter" or (failure == "child" and directory != tmp_path):
            fail()

        def entries():
            yield SimpleNamespace(
                name="z.txt", path=str(directory / "z.txt"),
                is_dir=(lambda **kw: fail()) if failure == "entry_type" else lambda **kw: False,
            )
            if failure == "iteration":
                fail()
            if failure == "child":
                yield SimpleNamespace(
                    name="child", path=str(directory / "child"), is_dir=lambda **kw: True,
                )

        try:
            yield entries()
            if failure == "exit":
                fail()
        finally:
            closed.append(directory)

    monkeypatch.setattr(identity.os, "scandir", scanner)
    selected, skipped = identity.select_artifact_sources(
        tmp_path, ["**/*.txt"], max_entries=3, max_files=1,
    )
    assert selected == []
    assert skipped == [{
        "path": "<selection>", "reason": "selection_scan_error",
        "error_type": "OSError", "errno": errno.EIO,
    }]
    assert scanned == ([tmp_path, tmp_path / "child"] if failure == "child" else [tmp_path])
    assert closed == ([] if failure == "enter" else [tmp_path])
