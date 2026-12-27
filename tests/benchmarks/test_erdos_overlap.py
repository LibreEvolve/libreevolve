from fractions import Fraction
from pathlib import Path

import pytest

from libreevolve.core.evaluator import CascadeEvaluator
from libreevolve.problems.benchmarks.erdos_overlap.validate import (
    evaluate,
    maximum_overlap,
)
from libreevolve.problems.loader import load_problem


PROBLEM = Path(__file__).resolve().parents[2] / "libreevolve/problems/benchmarks/erdos_overlap"


def test_constant_and_seed():
    assert maximum_overlap([(1, 2)]) == (Fraction(1, 2), Fraction(0))
    result = evaluate((PROBLEM / "initial_programs/seed.py").read_text())
    assert result["is_valid"] is True
    assert result["overlap"] == 0.5
    assert result["outputs"]["shift"] == 0.0


def test_shift_directions_and_subdivision():
    left = [(1, 1), (0, 1)]
    right = list(reversed(left))
    assert maximum_overlap(left) == (Fraction(1), Fraction(1))
    assert maximum_overlap(right) == (Fraction(1), Fraction(-1))
    assert maximum_overlap([(1, 1), (0, 1), (0, 1), (1, 1)]) == (Fraction(1, 2), Fraction(-1))
    asymmetric = [(0, 1), (1, 4), (3, 4), (1, 1)]
    value, shift = maximum_overlap(asymmetric)
    assert (value, shift) == (Fraction(3, 4), Fraction(-1))
    assert maximum_overlap([item for item in asymmetric for _ in range(3)]) == (value, shift)


@pytest.mark.parametrize("heights", [[], [(0, 1)], [(1, 1)], [(-1, 2), (3, 2)],
                                     [(1, 0)], [(True, 2)], [(1.0, 2)],
                                     [(1, 2)] * 257, [(1, 1000001)]])
def test_invalid_input(heights):
    with pytest.raises(ValueError):
        maximum_overlap(heights)


def test_evaluate_invalid_and_failure():
    for code in ("def construct(): return [(0, 1)]", "raise RuntimeError()", "x = 1"):
        result = evaluate(code)
        assert result["is_valid"] is False


def test_loader_smoke():
    problem = load_problem(PROBLEM)
    assert len(problem.initial_workspaces) == 1
    assert evaluate(problem.initial_workspaces[0].code)["is_valid"] is True


def test_seed_through_cascade():
    problem = load_problem(PROBLEM)
    result = CascadeEvaluator(problem).evaluate(problem.initial_workspaces[0].code, None)
    assert result.is_valid, (result.error, result.metadata, result.stderr)
    assert result.metrics == {"is_valid": True, "overlap": 0.5}
    assert result.metadata["program_outputs"]["value"] == {"shift": 0.0}


def test_invalid_witness_through_cascade():
    problem = load_problem(PROBLEM)
    result = CascadeEvaluator(problem).evaluate("def construct(): return [(0, 1)]", None)
    assert not result.is_valid
    assert result.error == "domain_invalid"
    assert result.metrics == {"is_valid": False, "overlap": 1.0}
    assert result.metadata["program_outputs"]["value"] == {"shift": 0.0}


def test_installed_distribution_loads_benchmark(tmp_path):
    import os
    import shutil
    import subprocess
    import sys
    import tarfile

    root = Path(__file__).resolve().parents[2]
    source = tmp_path / "source"
    shutil.copytree(root, source, ignore=shutil.ignore_patterns(
        ".git", "*.egg-info", "__pycache__", ".pytest_cache", "build", "dist"
    ))
    dist = tmp_path / "dist"
    subprocess.run(
        [sys.executable, "-m", "build", "--no-isolation", "--outdir", str(dist)],
        cwd=source, check=True, capture_output=True, text=True,
    )
    (sdist,) = dist.glob("*.tar.gz")
    with tarfile.open(sdist) as archive:
        names = archive.getnames()
        for filename in ("task_description.txt", "metrics.yaml"):
            assert any(name.endswith("/erdos_overlap/" + filename) for name in names)

    (wheel,) = dist.glob("*.whl")
    target = tmp_path / "installed"
    subprocess.run(
        [sys.executable, "-m", "pip", "install", "--no-deps", "--target", str(target), str(wheel)],
        cwd=tmp_path, check=True, capture_output=True, text=True,
    )
    script = '''
import pathlib, sys
sys.path.insert(0, sys.argv[1])
import libreevolve
from libreevolve.problems.loader import load_problem
from libreevolve.problems.benchmarks.erdos_overlap.validate import evaluate
problem_dir = pathlib.Path(libreevolve.__file__).parent / "problems/benchmarks/erdos_overlap"
assert problem_dir.is_relative_to(pathlib.Path(sys.argv[1]))
problem = load_problem(problem_dir)
assert problem.task_description
assert evaluate(problem.initial_workspaces[0].code)["is_valid"]
'''
    env = os.environ.copy()
    env.pop("PYTHONPATH", None)
    subprocess.run(
        [sys.executable, "-I", "-c", script, str(target)],
        cwd=tmp_path, env=env, check=True, capture_output=True, text=True,
    )
