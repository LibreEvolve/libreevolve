from concurrent.futures import ThreadPoolExecutor
import subprocess
import sys

import pytest

from libreevolve.core.candidate import validate_skeleton_preserved
from libreevolve.core.evaluator import CascadeEvaluator
from libreevolve.problems.loader import load_problem
from libreevolve.tools import problem_scaffold


@pytest.mark.parametrize("multi", [False, True])
def test_generated_problem_offline(tmp_path, multi):
    root = tmp_path / "problem"
    assert problem_scaffold.create_problem(root, multi_objective=multi) == root
    problem = load_problem(root)
    assert [m["direction"] for m in problem.metrics] == (
        ["maximize", "minimize"] if multi else ["maximize"]
    )
    assert (problem.fitness_aggregation is not None) == multi
    seed = problem.initial_programs[0]
    evaluator = CascadeEvaluator(problem)
    result = evaluator.evaluate(seed, None)
    assert result.is_valid, result.error
    assert result.fitness == 1.0
    broken = seed.replace("return abs(value)", "return 0")
    assert validate_skeleton_preserved(seed, broken, path="seed.py") is None
    assert not evaluator.evaluate(broken, None).is_valid
    assert validate_skeleton_preserved(seed, seed.replace('"""Seed', '"""Changed'), path="seed.py").startswith("skeleton_violation:")
    subprocess.run([sys.executable, "-m", "pytest", "-q", str(root / "test_template.py")], check=True)


@pytest.mark.parametrize("kind", ["file", "directory", "empty", "link"])
def test_refuses_existing_destination(tmp_path, kind):
    target = tmp_path / "problem"
    if kind == "file":
        target.write_text("keep")
    elif kind == "link":
        target.symlink_to(tmp_path / "missing")
    else:
        target.mkdir()
        if kind == "directory":
            (target / "keep").write_text("keep")
    with pytest.raises(FileExistsError):
        problem_scaffold.create_problem(target)
    if kind == "file":
        assert target.read_text() == "keep"
    elif kind == "directory":
        assert (target / "keep").read_text() == "keep"
    elif kind == "link":
        assert target.is_symlink()
    else:
        assert list(target.iterdir()) == []


def test_validation_failure_does_not_publish(tmp_path, monkeypatch):
    target = tmp_path / "problem"
    sentinel = tmp_path / "keep"
    sentinel.write_text("unchanged")
    def fail(_):
        raise ValueError("invalid template")
    monkeypatch.setattr(problem_scaffold, "load_problem", fail)
    with pytest.raises(ValueError, match="invalid template"):
        problem_scaffold.create_problem(target)
    assert not target.exists()
    assert sentinel.read_text() == "unchanged"
    assert sorted(p.name for p in tmp_path.iterdir()) == ["keep"]


def test_concurrent_generators_do_not_overwrite(tmp_path):
    target = tmp_path / "problem"
    def generate(_):
        try:
            problem_scaffold.create_problem(target)
            return "created"
        except FileExistsError:
            return "exists"
    with ThreadPoolExecutor(max_workers=2) as pool:
        assert sorted(pool.map(generate, range(2))) == ["created", "exists"]
    assert load_problem(target).initial_programs


def test_publication_failure_cleans_created_files(tmp_path, monkeypatch):
    from pathlib import Path

    target = tmp_path / "problem"
    original_open = Path.open

    def fail_on_metrics(path, *args, **kwargs):
        if path == target / "metrics.yaml":
            raise OSError("write failed")
        return original_open(path, *args, **kwargs)

    monkeypatch.setattr(Path, "open", fail_on_metrics)
    with pytest.raises(OSError, match="write failed"):
        problem_scaffold.create_problem(target)
    assert not target.exists()
    assert list(tmp_path.iterdir()) == []
