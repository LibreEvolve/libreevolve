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

from libreevolve.problems.examples.kernel_tiling import validate
from libreevolve.problems.benchmarks.kernel_tiling import validate as benchmark_validate
from libreevolve.problems.loader import load_problem


def test_dev_setuptools_supports_offline_sdist_builds():
    root = Path(__file__).resolve().parents[2]
    metadata = tomllib.loads((root / "pyproject.toml").read_text(encoding="utf-8"))
    dev = metadata["project"]["optional-dependencies"]["dev"]
    # The archive tests build without isolation, using the installed dev tools.
    setuptools = next(Requirement(item) for item in dev if item.startswith("setuptools>="))
    assert str(setuptools) in metadata["build-system"]["requires"]
    assert "77.0.2" not in setuptools.specifier  # SPDX license metadata needs 77.0.3


def test_sdist_contains_both_benchmark_assets(tmp_path):
    root = Path(__file__).resolve().parents[2]
    project = tmp_path / "project"
    project.mkdir()
    shutil.copy(root / "MANIFEST.in", project)
    for directory in ("examples/kernel_tiling", "benchmarks/sums_differences"):
        relative = Path("libreevolve/problems") / directory
        shutil.copytree(root / relative, project / relative, ignore=shutil.ignore_patterns("__pycache__"))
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
    for directory in ("examples/kernel_tiling", "benchmarks/sums_differences"):
        prefix = f"libreevolve/problems/{directory}"
        for asset in ("validate.py", "metrics.yaml", "task_description.txt", "initial_programs/seed.py"):
            assert f"{prefix}/{asset}" in members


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

# The benchmark task has its own plan contract and cost model. Keep the older
# examples/kernel_tiling checks above as compatibility coverage.
def test_benchmark_seed_is_valid_and_uses_shape_harness():
    seed = Path(benchmark_validate.__file__).parent / "initial_programs" / "seed.py"
    problem = load_problem(seed.parent.parent)
    assert problem.initial_programs == [seed.read_text(encoding="utf-8")]
    result = benchmark_validate.evaluate(problem.initial_programs[0])
    assert result["is_valid"]
    assert 0 < result["efficiency"] <= 1
    assert result["outputs"]["reason"] is None
    assert len(result["outputs"]["traffic"]) == len(benchmark_validate.SHAPES)


def test_benchmark_plan_handles_partial_tiles_against_independent_reference():
    a = np.arange(15, dtype=float).reshape(3, 5) / 7
    b = np.arange(20, dtype=float).reshape(5, 4) / 9
    output, traffic = benchmark_validate.execute_plan(a, b, (2, 3, 2, 1, 1, "mnk"))
    assert output.shape == (3, 4)
    assert np.allclose(output, a @ b, rtol=1e-5, atol=1e-5)
    assert traffic["hbm_a_elements"] > 0 and traffic["hbm_b_elements"] > 0


@pytest.mark.parametrize(
    "plan",
    ["None", "(1, 2)", "(1, 2, 3, 1, 1)", "(True, 2, 3, 1, 1, 'mnk')",
     "(1, 2, 3, 1, 1, 'mnn')", "(0, 2, 3, 1, 1, 'mnk')",
     "(65, 2, 3, 1, 1, 'mnk')", "(2, 2, 3, 3, 1, 'mnk')",
     "(2, 2, 3, 1, 3, 'mnk')"],
)
def test_benchmark_invalid_plan_never_executes(plan, monkeypatch):
    def forbidden(*args, **kwargs):
        pytest.fail("invalid plan reached trusted execution")
    monkeypatch.setattr(benchmark_validate, "execute_plan", forbidden)
    result = benchmark_validate.evaluate(f"def choose_plan(m, n, k): return {plan}")
    assert not result["is_valid"] and result["efficiency"] == 0


def test_benchmark_loop_orders_have_hand_checked_hbm_traffic():
    a = np.arange(15, dtype=float).reshape(3, 5)
    b = np.arange(20, dtype=float).reshape(5, 4)
    # mnk reads A once per output-column tile and writes C only after K.
    _, mnk = benchmark_validate.execute_plan(a, b, (2, 3, 2, 1, 1, "mnk"))
    assert mnk["hbm_a_elements"] == 30
    assert mnk["hbm_b_elements"] == 40
    assert mnk["hbm_c_read_elements"] == 0
    assert mnk["hbm_c_write_elements"] == 12
    assert mnk["hbm_bytes"] == 8 * 82
    assert np.allclose(benchmark_validate.execute_plan(a, b, (2, 3, 2, 1, 1, "mnk"))[0], a @ b, rtol=1e-5, atol=1e-5)

    # mkn reuses A across output-column tiles, while K spills partial C tiles.
    _, mkn = benchmark_validate.execute_plan(a, b, (2, 3, 2, 1, 1, "mkn"))
    assert mkn["hbm_a_elements"] == 15
    assert mkn["hbm_b_elements"] == 40
    assert mkn["hbm_c_read_elements"] == 24
    assert mkn["hbm_c_write_elements"] == 36
    assert mkn["hbm_bytes"] == 8 * 115
    assert np.allclose(benchmark_validate.execute_plan(a, b, (2, 3, 2, 1, 1, "mkn"))[0], a @ b, rtol=1e-5, atol=1e-5)


def test_benchmark_register_blocking_changes_sram_traffic():
    a = np.arange(15, dtype=float).reshape(3, 5)
    b = np.arange(20, dtype=float).reshape(5, 4)
    _, scalar = benchmark_validate.execute_plan(a, b, (2, 3, 2, 1, 1, "mnk"))
    _, blocked = benchmark_validate.execute_plan(a, b, (2, 3, 2, 2, 3, "mnk"))
    assert scalar["sram_elements"] == 192
    assert blocked["sram_elements"] == 142
    assert blocked["sram_bytes"] != scalar["sram_bytes"]


def test_benchmark_uses_shape_specific_plans_and_rejects_bad_harness_plan(monkeypatch):
    calls = []
    original_execute = benchmark_validate.execute_plan

    def observed(a, b, plan):
        calls.append(plan)
        return original_execute(a, b, plan)

    monkeypatch.setattr(benchmark_validate, "execute_plan", observed)
    code = "def choose_plan(m, n, k): return (2, 3, 2, 1, 1, 'mnk') if m == 16 else (3, 2, 4, 1, 1, 'mkn')"
    result = benchmark_validate.evaluate(code)
    assert result["is_valid"]
    assert calls[:len(benchmark_validate.SHAPES)] == [
        (2, 3, 2, 1, 1, "mnk"), (3, 2, 4, 1, 1, "mkn"),
        (3, 2, 4, 1, 1, "mkn"), (3, 2, 4, 1, 1, "mkn"),
        (3, 2, 4, 1, 1, "mkn"),
    ]

    def forbidden(*args, **kwargs):
        pytest.fail("invalid shape plan reached execution")

    monkeypatch.setattr(benchmark_validate, "execute_plan", forbidden)
    invalid = "calls = 0\ndef choose_plan(m, n, k):\n global calls\n calls += 1\n return (1, 1, 1, 1, 1, 'mnk') if calls < 13 else (0, 1, 1, 1, 1, 'mnk')"
    result = benchmark_validate.evaluate(invalid)
    assert not result["is_valid"]


def test_benchmark_wrong_product_cannot_score(monkeypatch):
    original = benchmark_validate.execute_plan

    def wrong(a, b, plan):
        output, traffic = original(a, b, plan)
        output[0, 0] += 1
        return output, traffic

    monkeypatch.setattr(benchmark_validate, "execute_plan", wrong)
    verdict = benchmark_validate.evaluate("def choose_plan(m,n,k): return (4,4,4,2,2,'mnk')")
    assert not verdict["is_valid"] and verdict["efficiency"] == 0


def test_benchmark_failed_shape_harness_cannot_score(monkeypatch):
    monkeypatch.setattr(benchmark_validate, "run_matrix", lambda candidate: {"passed": False})
    verdict = benchmark_validate.evaluate("def choose_plan(m,n,k): return (4,4,4,2,2,'mnk')")
    assert not verdict["is_valid"] and verdict["efficiency"] == 0
