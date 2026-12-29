"""Candidate input failures must stop benchmark verification."""

import os
from pathlib import Path
from unittest.mock import Mock

import pytest
from click.testing import CliRunner

from libreevolve import cli_benchmarks as bench
from libreevolve.cli import cli


def _invoke(candidate):
    return CliRunner().invoke(
        cli, ["benchmark", "verify", "sorting", "--candidate", str(candidate)]
    )


def _main(root):
    (root / "main.py").write_text("def sort_list(x): return sorted(x)\n", encoding="utf-8")


def test_linked_subtree_is_refused_before_verification(tmp_path, monkeypatch):
    candidate = tmp_path / "candidate"
    candidate.mkdir()
    _main(candidate)
    target = tmp_path / "target"
    target.mkdir()
    try:
        (candidate / "linked").symlink_to(target, target_is_directory=True)
    except (OSError, NotImplementedError):
        pytest.skip("directory symlinks unavailable")
    verify = Mock()
    monkeypatch.setattr(bench, "verify_benchmark", verify)
    result = _invoke(candidate)
    assert result.exit_code != 0
    assert "link" in result.output
    verify.assert_not_called()


def test_directory_scan_failure_is_refused_before_verification(tmp_path, monkeypatch):
    _main(tmp_path)
    subtree = tmp_path / "subtree"
    subtree.mkdir()
    real_scandir = os.scandir

    def failing_scandir(path):
        if Path(path) == subtree:
            raise PermissionError("injected scan failure")
        return real_scandir(path)

    monkeypatch.setattr(os, "scandir", failing_scandir)
    verify = Mock()
    monkeypatch.setattr(bench, "verify_benchmark", verify)
    result = _invoke(tmp_path)
    assert result.exit_code != 0
    assert "injected scan failure" in result.output
    verify.assert_not_called()


@pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="FIFOs unavailable")
def test_special_file_is_refused_before_read_or_verification(tmp_path, monkeypatch):
    _main(tmp_path)
    fifo = tmp_path / "pipe"
    os.mkfifo(fifo)
    read_bytes = Path.read_bytes

    def guarded_read(path):
        assert path != fifo, "special file must not be opened"
        return read_bytes(path)

    monkeypatch.setattr(Path, "read_bytes", guarded_read)
    verify = Mock()
    monkeypatch.setattr(bench, "verify_benchmark", verify)
    result = _invoke(tmp_path)
    assert result.exit_code != 0
    assert "regular file" in result.output
    verify.assert_not_called()


def test_nested_workspace_with_text_binary_and_cache(tmp_path):
    _main(tmp_path)
    nested = tmp_path / "nested"
    nested.mkdir()
    (nested / "helper.py").write_text("value = 1\n", encoding="utf-8")
    (nested / "asset.bin").write_bytes(b"\xff\x00\x81")
    (nested / "ignored.pyc").write_bytes(b"cache")
    cache = nested / "__pycache__"
    cache.mkdir()
    (cache / "ignored.py").write_text("cached", encoding="utf-8")
    workspace = bench.candidate_workspace(tmp_path)
    assert workspace.primary_file == "main.py"
    assert workspace.files == {
        "main.py": "def sort_list(x): return sorted(x)\n",
        "nested/helper.py": "value = 1\n",
    }
    assert [item["path"] for item in workspace.static_files] == ["nested/asset.bin"]
    output = tmp_path / "output"
    workspace.materialize(output)
    assert (output / "nested" / "asset.bin").read_bytes() == b"\xff\x00\x81"
