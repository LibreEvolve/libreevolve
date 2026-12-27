import hashlib
import json
from pathlib import Path

import pytest

from libreevolve.core.candidate import CandidateMaterializationError, CandidateWorkspace
from libreevolve.core.evaluator import CascadeEvaluator
from libreevolve.problems.loader import Problem


def _workspace(source, payload=b"original"):
    return CandidateWorkspace(
        files={"main.py": "x = 1\n"},
        primary_file="main.py",
        static_files=[{
            "path": "fixtures/input.bin",
            "kind": "binary",
            "sha256": hashlib.sha256(payload).hexdigest(),
            "bytes": len(payload),
            "source_kind": "copied_static_asset",
            "source_copy_path": str(source),
            "mutation_policy": "immutable",
        }],
    )


def _evaluator(root):
    marker = root / "validated"
    problem_dir = root / "problem"
    problem_dir.mkdir()
    validator = problem_dir / "validate.py"
    validator.write_text(
        "from pathlib import Path\n"
        f"def evaluate(candidate):\n    Path({str(marker)!r}).write_text('yes')\n"
        "    return {'score': 1.0, 'is_valid': True}\n",
        encoding="utf-8",
    )
    problem = Problem(
        name="test", task_description="test",
        metrics=[{"name": "score", "primary": True, "bounds": [0.0, 1.0]}],
        primary_metric="score", primary_bounds=(0.0, 1.0),
        validate_path=validator, initial_programs=[], problem_dir=problem_dir,
    )
    return CascadeEvaluator(problem), marker


def test_source_fixture_is_verified_before_each_evaluation(tmp_path):
    root = tmp_path.resolve()
    source = root / "source.bin"
    source.write_bytes(b"original")
    workspace = _workspace(source)
    evaluator, marker = _evaluator(root)

    result = evaluator.evaluate(workspace, None)
    assert result.is_valid
    assert marker.read_text() == "yes"
    marker.unlink()
    source.write_bytes(b"modified")  # Same length, so the digest check must catch it.

    result = evaluator.evaluate(workspace, None)
    assert not result.is_valid
    assert result.error == "materialization_error"
    assert not marker.exists()
    diagnostic = result.metadata["materialization_error"]
    assert diagnostic["reason"] == "static_source_copy_sha256_mismatch"
    assert diagnostic["paths"] == ["fixtures/input.bin"]
    assert str(root) not in json.dumps(diagnostic)


@pytest.mark.parametrize("failure", ["missing", "link", "linked_ancestor", "size"])
def test_source_failures_have_portable_diagnostics(tmp_path, failure):
    root = tmp_path.resolve()
    source = root / "source.bin"
    source.write_bytes(b"original")
    if failure == "missing":
        source.unlink()
        reason = "static_source_copy_not_file"
    elif failure == "size":
        source.write_bytes(b"short")
        reason = "static_source_copy_byte_count_mismatch"
    else:
        target = source
        link = root / "link"
        if failure == "linked_ancestor":
            directory = root / "real"
            directory.mkdir()
            source.rename(directory / "source.bin")
            target = directory
        try:
            link.symlink_to(target, target_is_directory=failure == "linked_ancestor")
        except (OSError, NotImplementedError):
            pytest.skip("symlinks unavailable")
        source = link / "source.bin" if failure == "linked_ancestor" else link
        reason = "static_source_copy_" + failure
    workspace = _workspace(source)
    evaluator, marker = _evaluator(root)

    with pytest.raises(CandidateMaterializationError) as caught:
        workspace.materialize(root / "candidate")
    assert caught.value.reason == reason
    assert caught.value.paths == ("fixtures/input.bin",)
    assert str(root) not in str(caught.value)

    result = evaluator.evaluate(workspace, None)
    assert result.error == "materialization_error"
    assert not marker.exists()
    diagnostic = result.metadata["materialization_error"]
    assert diagnostic["reason"] == reason
    assert diagnostic["paths"] == ["fixtures/input.bin"]
    assert str(root) not in json.dumps(diagnostic)


def test_source_read_failure_has_portable_diagnostics(tmp_path, monkeypatch):
    root = tmp_path.resolve()
    source = root / "source.bin"
    source.write_bytes(b"original")
    workspace = _workspace(source)
    evaluator, marker = _evaluator(root)
    read_bytes = Path.read_bytes

    def fail_source_read(path):
        if path == source:
            raise OSError(f"cannot read {source}")
        return read_bytes(path)

    monkeypatch.setattr(Path, "read_bytes", fail_source_read)
    with pytest.raises(CandidateMaterializationError) as caught:
        workspace.materialize(root / "candidate")
    assert caught.value.reason == "static_source_copy_read_failed"
    assert caught.value.paths == ("fixtures/input.bin",)
    assert str(root) not in str(caught.value)

    result = evaluator.evaluate(workspace, None)
    assert result.error == "materialization_error"
    assert not marker.exists()
    diagnostic = result.metadata["materialization_error"]
    assert diagnostic["reason"] == "static_source_copy_read_failed"
    assert diagnostic["paths"] == ["fixtures/input.bin"]
    assert str(root) not in json.dumps(diagnostic)


@pytest.mark.parametrize("failure_at", ["source", "ancestor"])
def test_source_link_inspection_failure_has_portable_diagnostics(
    tmp_path, monkeypatch, failure_at
):
    root = tmp_path.resolve()
    private = root / "private"
    private.mkdir()
    source = private / "source.bin"
    source.write_bytes(b"original")
    workspace = _workspace(source)
    evaluator, marker = _evaluator(root)
    original_lstat = Path.lstat
    inaccessible = source if failure_at == "source" else private

    def fail_lstat(path, *args, **kwargs):
        if path == inaccessible:
            raise PermissionError(13, "Permission denied", str(path))
        return original_lstat(path, *args, **kwargs)

    monkeypatch.setattr(Path, "lstat", fail_lstat)
    with pytest.raises(CandidateMaterializationError) as caught:
        workspace.materialize(root / "candidate")
    assert caught.value.reason == "static_source_copy_read_failed"
    assert caught.value.paths == ("fixtures/input.bin",)
    assert str(root) not in str(caught.value)

    result = evaluator.evaluate(workspace, None)
    assert result.error == "materialization_error"
    assert not marker.exists()
    diagnostic = result.metadata["materialization_error"]
    assert diagnostic["reason"] == "static_source_copy_read_failed"
    assert diagnostic["paths"] == ["fixtures/input.bin"]
    assert str(root) not in json.dumps(diagnostic)
