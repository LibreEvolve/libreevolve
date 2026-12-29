from asyncio import CancelledError
from fractions import Fraction
from pathlib import Path
import subprocess
import sys

import pytest

from libreevolve.core.evaluator import CascadeEvaluator
from libreevolve.core.path_utils import is_path_link
from libreevolve.problems.benchmarks.erdos_overlap import validate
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


def test_evaluate_propagates_candidate_interrupt():
    with pytest.raises(KeyboardInterrupt):
        evaluate("def construct(): raise KeyboardInterrupt()")


def test_evaluate_propagates_verifier_cancellation(monkeypatch):
    def cancel(heights):
        raise CancelledError

    monkeypatch.setattr(validate, "maximum_overlap", cancel)
    with pytest.raises(CancelledError):
        evaluate("def construct(): return [(1, 2)]")


def test_loader_smoke():
    problem = load_problem(PROBLEM)
    assert len(problem.initial_workspaces) == 1
    assert evaluate(problem.initial_workspaces[0].code)["is_valid"] is True


def test_roadmap_lists_available_math_verifiers():
    roadmap = (PROBLEM.parents[3] / "docs/roadmap.md").read_text()
    section = roadmap.split("### 7. Math & Systems Benchmarks", 1)[1].split("### 8.", 1)[0]
    available = section.split("Available today", 1)[1].split("- Planned:", 1)[0]
    assert "libreevolve/problems/benchmarks/erdos_overlap" in available
    assert "exact verifier" in available
    assert "standalone Hadamard verifier" in available
    assert "three-tier storage simulator" in available
    assert "exact rational 2D star-discrepancy utility" in available
    assert "cache-policy simulator" in available
    assert "binary codebook verifier" in available
    assert "van der Waerden coloring verifier" in available
    assert not any(line.startswith(("<<<<<<<", "=======", ">>>>>>>")) for line in section.splitlines())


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


def _stage_tracked_files(root, destination):
    import os
    import shutil

    tracked = subprocess.run(
        ["git", "ls-files", "-z"], cwd=root, check=True, capture_output=True,
    ).stdout
    for entry in tracked.split(b"\0"):
        if not entry:
            continue
        relative = Path(os.fsdecode(entry))
        source = root
        for part in relative.parts:
            source = source / part
            if is_path_link(source):
                break
        else:
            if source.is_file():
                target = destination / relative
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(source, target)


@pytest.fixture
def checkout(tmp_path):
    root = tmp_path / "checkout"
    root.mkdir()
    subprocess.run(["git", "init", "-q", str(root)], check=True)
    (root / "tracked.txt").write_text("build input")
    subprocess.run(["git", "add", "tracked.txt"], cwd=root, check=True)
    return root


def test_staging_uses_only_tracked_files(checkout):
    (checkout / ".env").write_text("private")
    (checkout / ".venv").mkdir()
    (checkout / ".venv" / "local").write_text("local")
    destination = checkout / "temporary" / "source"
    _stage_tracked_files(checkout, destination)
    assert (destination / "tracked.txt").read_text() == "build input"
    assert list(destination.iterdir()) == [destination / "tracked.txt"]


def test_staging_skips_tracked_file_replaced_by_symlink(checkout, tmp_path):
    outside = tmp_path / "outside"
    outside.write_text("outside")
    tracked = checkout / "tracked.txt"
    tracked.unlink()
    try:
        tracked.symlink_to(outside)
    except (OSError, NotImplementedError) as exc:
        pytest.skip(f"symlink creation is unavailable: {exc}")

    destination = tmp_path / "source"
    _stage_tracked_files(checkout, destination)
    assert not (destination / tracked.name).exists()


def test_staging_skips_tracked_file_under_junction(checkout, tmp_path, monkeypatch):
    docs = checkout / "docs"
    docs.mkdir()
    roadmap = docs / "roadmap.md"
    roadmap.write_text("original")
    subprocess.run(["git", "add", "docs/roadmap.md"], cwd=checkout, check=True)
    roadmap.unlink()
    docs.rmdir()
    if sys.platform == "win32":
        outside = tmp_path / "outside"
        outside.mkdir()
        (outside / roadmap.name).write_text("outside")
        result = subprocess.run(
            ["cmd", "/c", "mklink", "/J", str(docs), str(outside)], capture_output=True,
        )
        if result.returncode:
            pytest.skip(f"junction creation is unavailable: {result.stderr or result.stdout}")
    else:
        docs.mkdir()
        roadmap.write_text("outside")
        monkeypatch.setattr(Path, "is_junction", lambda path: path == docs, raising=False)

    assert roadmap.read_text() == "outside"
    destination = tmp_path / "source"
    _stage_tracked_files(checkout, destination)
    assert not (destination / "docs" / roadmap.name).exists()
    assert (destination / "tracked.txt").read_text() == "build input"


def test_installed_distribution_loads_benchmark(tmp_path):
    import os
    import tarfile
    import zipfile

    root = Path(__file__).resolve().parents[2]
    source = tmp_path / "source"
    _stage_tracked_files(root, source)
    overlap = PROBLEM.relative_to(root)
    local_files = {
        (overlap / directory / filename).as_posix()
        for directory in ("", "initial_programs")
        for filename in ("local.yaml", "notes.txt")
    }
    for path in local_files:
        (source / path).write_text("local data", encoding="utf-8")

    # Build both archives directly so an sdist filter cannot hide a wheel leak.
    dist = tmp_path / "dist"
    subprocess.run(
        [sys.executable, "-m", "build", "--sdist", "--wheel", "--no-isolation", "--outdir", str(dist)],
        cwd=source, check=True, capture_output=True, text=True,
    )
    (sdist,) = dist.glob("*.tar.gz")
    with tarfile.open(sdist) as archive:
        sdist_names = {name.partition("/")[2] for name in archive.getnames()}
    (wheel,) = dist.glob("*.whl")
    with zipfile.ZipFile(wheel) as archive:
        wheel_names = set(archive.namelist())
    for names in (sdist_names, wheel_names):
        assert not local_files.intersection(names)
        assert "libreevolve/problems/benchmarks/fhe_ntt_scheduling/README.md" in names
        for task in ("erdos_overlap", "fhe_ntt_scheduling", "sums_differences"):
            for filename in ("task_description.txt", "metrics.yaml", "validate.py", "initial_programs/seed.py"):
                assert f"libreevolve/problems/benchmarks/{task}/{filename}" in names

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
from libreevolve.problems.benchmarks.erdos_overlap.validate import evaluate as overlap
from libreevolve.problems.benchmarks.fhe_ntt_scheduling.validate import evaluate as scheduling
from libreevolve.problems.benchmarks.sums_differences.validate import evaluate as sums
benchmarks = pathlib.Path(libreevolve.__file__).parent / "problems/benchmarks"
assert benchmarks.is_relative_to(pathlib.Path(sys.argv[1]))
for task, evaluate in (
    ("erdos_overlap", overlap),
    ("fhe_ntt_scheduling", scheduling),
    ("sums_differences", sums),
):
    problem = load_problem(benchmarks / task)
    assert problem.task_description and problem.initial_workspaces
    assert evaluate(problem.initial_workspaces[0].code)["is_valid"]
'''
    env = os.environ.copy()
    env.pop("PYTHONPATH", None)
    subprocess.run(
        [sys.executable, "-I", "-c", script, str(target)],
        cwd=tmp_path, env=env, check=True, capture_output=True, text=True,
    )
