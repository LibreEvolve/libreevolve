"""Offline correctness and cost checks for the tiling example."""

from pathlib import Path
import shutil
import subprocess
import sys
import tarfile
import tomllib

import numpy as np
import pytest
from packaging.requirements import Requirement

from libreevolve.core.path_utils import is_path_link
from libreevolve.problems.examples.kernel_tiling import validate
from libreevolve.problems.loader import load_problem


def test_dev_setuptools_supports_offline_sdist_builds():
    root = Path(__file__).resolve().parents[2]
    metadata = tomllib.loads((root / "pyproject.toml").read_text(encoding="utf-8"))
    dev = metadata["project"]["optional-dependencies"]["dev"]
    # The archive tests build without isolation, using the installed dev tools.
    setuptools = next(Requirement(item) for item in dev if item.startswith("setuptools>="))
    assert str(setuptools) in metadata["build-system"]["requires"]
    assert "77.0.2" not in setuptools.specifier  # SPDX license metadata needs 77.0.3


TASKS = ("examples/kernel_tiling", "benchmarks/sums_differences", "benchmarks/erdos_overlap")
ASSETS = ("validate.py", "metrics.yaml", "task_description.txt", "initial_programs/seed.py")


def _stage_file(root, project, relative):
    source = root
    for part in relative.parts:
        source = source / part
        if is_path_link(source):
            return
    if source.is_file():
        target = project / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(source, target)


def _build_sdist(root, tmp_path):
    project = tmp_path / "project"
    project.mkdir()
    _stage_file(root, project, Path("MANIFEST.in"))
    for directory in TASKS:
        for asset in ASSETS:
            _stage_file(root, project, Path("libreevolve/problems") / directory / asset)
    (project / "setup.py").write_text(
        "from setuptools import setup, find_namespace_packages\n"
        "setup(name='manifest-check', version='1', packages=find_namespace_packages())\n",
        encoding="utf-8",
    )
    output = tmp_path / "dist"
    subprocess.run(
        [sys.executable, "-m", "build", "--sdist", "--no-isolation", "--outdir", str(output)],
        cwd=project, check=True, capture_output=True, text=True,
    )
    with tarfile.open(next(output.glob("*.tar.gz"))) as archive:
        members = {name.split("/", 1)[1] for name in archive.getnames() if "/" in name}
    return project, members


def test_sdist_contains_benchmark_assets(tmp_path):
    root = Path(__file__).resolve().parents[2]
    _, members = _build_sdist(root, tmp_path)
    for directory in TASKS:
        for asset in ASSETS:
            assert f"libreevolve/problems/{directory}/{asset}" in members


@pytest.mark.parametrize("with_links", [False, True])
def test_sdist_excludes_local_files_and_links(tmp_path, with_links):
    root = tmp_path / "checkout"
    for directory in TASKS:
        task = root / "libreevolve/problems" / directory
        (task / "initial_programs").mkdir(parents=True)
        for asset in ASSETS:
            (task / asset).write_text("")
    _stage_file(Path(__file__).resolve().parents[2], root, Path("MANIFEST.in"))
    prefix = Path("libreevolve/problems/benchmarks/erdos_overlap")
    overlap = root / prefix
    (overlap / "local.yaml").write_text("local")
    excluded = ["local.yaml"]
    if with_links:
        outside = tmp_path / "outside"
        outside.mkdir()
        (outside / "seed.py").write_text("outside")
        (overlap / "metrics.yaml").unlink()
        shutil.rmtree(overlap / "initial_programs")
        try:
            (overlap / "metrics.yaml").symlink_to(outside / "seed.py")
            (overlap / "initial_programs").symlink_to(outside, target_is_directory=True)
        except (OSError, NotImplementedError) as exc:
            pytest.skip(f"symlink creation is unavailable: {exc}")
        excluded = ["metrics.yaml", "initial_programs/seed.py", "local.yaml"]

    project, members = _build_sdist(root, tmp_path)
    assert (prefix / "task_description.txt").as_posix() in members
    for asset in excluded:
        assert not (project / prefix / asset).exists()
        assert (prefix / asset).as_posix() not in members


def test_seed_loads_and_scores_repeatably():
    seed = Path(validate.__file__).parent / "initial_programs" / "seed.py"
    problem = load_problem(seed.parent.parent)
    assert problem.initial_programs == [seed.read_text(encoding="utf-8")]
    first = validate.evaluate(problem.initial_programs[0])
    assert first == validate.evaluate(seed.read_text(encoding="utf-8"))
    assert first["is_valid"]
    assert 0 < first["efficiency"] <= 1


def test_tile_costs_contrast():
    small = validate.evaluate("def choose_tiles(m, n, k): return (1, 1, 1)")
    larger = validate.evaluate("def choose_tiles(m, n, k): return (8, 8, 8)")
    assert small["is_valid"] and larger["is_valid"]
    assert larger["efficiency"] > small["efficiency"]
    assert validate.tile_efficiency(8, 8, 8, (8, 8, 8)) == 1.0
    assert validate.tile_efficiency(9, 9, 9, (8, 8, 8)) < validate.tile_efficiency(8, 8, 8, (8, 8, 8))


def test_partial_tiles_match_reference():
    a = np.arange(35, dtype=float).reshape(5, 7) / 7
    b = np.arange(63, dtype=float).reshape(7, 9) / 9
    assert np.allclose(validate.blocked_product(a, b, (3, 4, 2)), a @ b, rtol=1e-10, atol=1e-10)


@pytest.mark.parametrize("result", ["None", "(1, 2)", "[1, 2, 3, 4]", "(True, 2, 3)", "(1.0, 2, 3)", "(0, 2, 3)", "(65, 2, 3)", "'123'"])
def test_invalid_choices_are_rejected_before_multiplication(result, monkeypatch):
    def forbidden(*args):
        pytest.fail("invalid choice reached multiplication")
    monkeypatch.setattr(validate, "blocked_product", forbidden)
    verdict = validate.evaluate(f"def choose_tiles(m, n, k): return {result}")
    assert not verdict["is_valid"] and verdict["efficiency"] == 0


def test_later_invalid_choice_is_rejected_before_any_multiplication(monkeypatch):
    def forbidden(*args):
        pytest.fail("invalid choice reached multiplication")
    monkeypatch.setattr(validate, "blocked_product", forbidden)
    code = "calls = 0\ndef choose_tiles(m, n, k):\n global calls\n calls += 1\n return (1, 1, 1) if calls == 1 else None"
    assert not validate.evaluate(code)["is_valid"]


@pytest.mark.parametrize("code", ["invalid python !", "x = 1", "raise RuntimeError()", "def choose_tiles(m, n, k): raise ValueError()"])
def test_candidate_errors_are_rejected(code):
    verdict = validate.evaluate(code)
    assert not verdict["is_valid"] and verdict["efficiency"] == 0


@pytest.mark.parametrize("value", [0.0, float('nan'), float('inf')])
def test_bad_products_never_earn_efficiency(value, monkeypatch):
    monkeypatch.setattr(validate, "blocked_product", lambda a, b, tiles: np.full((a.shape[0], b.shape[1]), value))
    verdict = validate.evaluate("def choose_tiles(m, n, k): return (4, 4, 4)")
    assert not verdict["is_valid"] and verdict["efficiency"] == 0
