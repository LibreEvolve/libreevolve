"""Copied static assets are verified on every evaluation, even after edits."""

import hashlib
import json
import os

from libreevolve.core.candidate import CandidateWorkspace, apply_workspace_mutation
from libreevolve.core.evaluator import CascadeEvaluator
from libreevolve.problems.loader import Problem


def test_copied_asset_is_rechecked_after_each_evaluation_and_round_trip(tmp_path):
    root = tmp_path.resolve()
    source = root / "source.bin"
    marker = root / "validator-calls.txt"
    original = b"\xfforiginal fixture\x00"
    substituted = b"\xffreplaced fixture\x00"
    assert len(original) == len(substituted)
    source.write_bytes(original)
    original_stat = source.stat()
    problem_dir = root / "problem"
    problem_dir.mkdir()
    validator = problem_dir / "validate.py"
    validator.write_text(
        "from pathlib import Path\n"
        "def evaluate(code, workspace):\n"
        f"    with Path({str(marker)!r}).open('a', encoding='utf-8') as calls:\n"
        "        calls.write('called\\n')\n"
        f"    assert (Path(workspace) / 'fixtures/input.bin').read_bytes() == {original!r}\n"
        "    return {'score': 1.0, 'is_valid': True}\n",
        encoding="utf-8",
    )
    problem = Problem(
        name="rechecks",
        task_description="Test static asset rechecks",
        metrics=[{"name": "score", "primary": True, "bounds": [0.0, 1.0]}],
        primary_metric="score",
        primary_bounds=(0.0, 1.0),
        validate_path=validator,
        initial_programs=[],
        problem_dir=problem_dir,
    )
    workspace = CandidateWorkspace(
        files={"main.py": "value = 1\n"},
        primary_file="main.py",
        static_files=[{
            "path": "fixtures/input.bin",
            "kind": "binary",
            "mutation_policy": "immutable",
            "sha256": hashlib.sha256(original).hexdigest(),
            "bytes": len(original),
            "source_kind": "copied_static_asset",
            "source_copy_path": str(source),
        }],
    )
    static_record = workspace.to_dict()["static_files"]
    assert static_record[0]["source_copy_path"] == str(source)
    evaluator = CascadeEvaluator(problem)

    def write_source(data):
        source.write_bytes(data)
        try:
            os.utime(source, ns=(original_stat.st_atime_ns, original_stat.st_mtime_ns))
        except (OSError, NotImplementedError):
            pass  # Some filesystems do not support restoring timestamps.

    def check_sequence(candidate, previous_calls):
        result = evaluator.evaluate(candidate, None)
        assert result.is_valid is True, (result.error, result.metadata, result.stages)
        assert result.error is None
        assert marker.read_text(encoding="utf-8").splitlines() == ["called"] * (previous_calls + 1)

        write_source(substituted)
        result = evaluator.evaluate(candidate, None)
        assert result.is_valid is False
        assert result.error == "materialization_error"
        error = result.metadata["materialization_error"]
        assert error["exception_type"] == "CandidateMaterializationError"
        assert error["reason"] == "static_source_copy_sha256_mismatch"
        assert error["paths"] == ["fixtures/input.bin"]
        assert str(root) not in json.dumps(error)
        assert marker.read_text(encoding="utf-8").splitlines() == ["called"] * (previous_calls + 1)

        write_source(original)
        result = evaluator.evaluate(candidate, None)
        assert result.is_valid is True, (result.error, result.metadata, result.stages)
        assert result.error is None
        assert marker.read_text(encoding="utf-8").splitlines() == ["called"] * (previous_calls + 2)
        assert candidate.to_dict()["static_files"] == static_record

    check_sequence(workspace, 0)
    child, error = apply_workspace_mutation(workspace, "value = 2\n", "full")
    assert error is None
    assert child.files["main.py"] == "value = 2\n"
    assert child.to_dict()["static_files"] == static_record
    restored = CandidateWorkspace.from_dict(json.loads(json.dumps(child.to_dict())))
    assert restored.to_dict()["static_files"] == static_record
    check_sequence(restored, 2)
