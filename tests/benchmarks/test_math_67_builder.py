from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest

from libreevolve.problems.loader import load_problem
from libreevolve.problems.benchmarks.math_67_verifiers import build_problem


def _evaluate(problem_dir: Path, candidate: str) -> dict:
    spec = importlib.util.spec_from_file_location("generated_validator", problem_dir / "validate.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module.evaluate(candidate)


@pytest.mark.parametrize(
    ("problem_id", "parameters", "seed_name", "metric"),
    [
        ("ae-math-36", {"n": 26}, "circle_packing", "sum_radii"),
        ("ae-math-34", {"n": 12, "dimension": 3}, "spherical_code", "max_signed_squared_cosine"),
    ],
)
def test_builds_loadable_problem_and_seed_evaluates(
    tmp_path: Path, problem_id: str, parameters: dict, seed_name: str, metric: str
) -> None:
    destination = build_problem(problem_id, tmp_path / seed_name, parameters=parameters)
    problem = load_problem(destination)
    assert problem.initial_programs
    seed = (destination / "initial_programs" / "seed.py").read_text(encoding="utf-8")
    result = _evaluate(destination, seed)
    assert result["is_valid"] is True
    assert result[metric] > 0

    if problem_id == "ae-math-34":
        invalid = seed.replace(
            "    return [\n", "    return [(Fraction(0), Fraction(0), Fraction(0)),\n", 1
        )
        rejected = _evaluate(destination, invalid)
        assert rejected["is_valid"] is False


@pytest.mark.parametrize(
    ("problem_id", "parameters"),
    [
        ("ae-math-99", {"n": 1}),
        ("ae-math-36", {"n": 32}),
        ("ae-math-34", {"n": 12, "dimension": 2}),
        ("ae-math-34", {"n": 12}),
    ],
)
def test_rejects_unsupported_or_inconsistent_selection_without_writing(
    tmp_path: Path, problem_id: str, parameters: dict
) -> None:
    destination = tmp_path / "problem"
    with pytest.raises((KeyError, ValueError)):
        build_problem(problem_id, destination, parameters=parameters)
    assert not destination.exists()


def test_refuses_occupied_destination_without_touching_it(tmp_path: Path) -> None:
    destination = tmp_path / "occupied"
    destination.mkdir()
    marker = destination / "keep.txt"
    marker.write_text("keep", encoding="utf-8")
    with pytest.raises(FileExistsError):
        build_problem("ae-math-36", destination, parameters={"n": 26})
    assert marker.read_text(encoding="utf-8") == "keep"
    assert sorted(p.name for p in destination.iterdir()) == ["keep.txt"]


def test_failed_validation_leaves_no_partial_directory(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import libreevolve.problems.benchmarks.math_67_verifiers as builder

    destination = tmp_path / "failed"

    def fail(_path: Path) -> None:
        raise RuntimeError("injected validation failure")

    monkeypatch.setattr(builder, "load_problem", fail)
    with pytest.raises(RuntimeError, match="injected validation failure"):
        builder.build_problem("ae-math-36", destination, parameters={"n": 26})
    assert not destination.exists()
    assert list(tmp_path.iterdir()) == []
