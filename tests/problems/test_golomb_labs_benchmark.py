from fractions import Fraction
from itertools import product
from pathlib import Path

import pytest
import yaml

from libreevolve.cli_benchmarks import scaffold_problem
from libreevolve.core.evaluator import CascadeEvaluator
from libreevolve.problems.benchmarks.golomb_labs import (
    verify_golomb_ruler,
    verify_labs_sequence,
)
from libreevolve.problems.examples.golomb_labs.validate import evaluate
from libreevolve.problems.loader import load_problem


@pytest.mark.parametrize("marks,length", [([0, 1, 4, 6], 6), ([0, 1, 4, 9, 11], 11)])
def test_golomb_witnesses(marks, length):
    result = verify_golomb_ruler(marks, len(marks))
    assert result.length == length
    assert result.objective == -length


@pytest.mark.parametrize(
    "marks,order",
    [([], 0), ([0], 1), ([0, 1], 3), ([0, 1], True), ([0, 1], 2.0),
     ([1, 2], 2), ([-1, 0], 2), ([0, 0], 2), ([0, 2, 1], 3),
     ([0, 1, 2], 3), ([0, 1, 4, 5], 4), ([0, True], 2),
     ([0, 1.0], 2), ([0, '1'], 2)],
)
def test_golomb_rejects_invalid_input(marks, order):
    with pytest.raises(ValueError):
        verify_golomb_ruler(marks, order)


def test_barker_13():
    result = verify_labs_sequence([1, 1, 1, 1, 1, -1, -1, 1, 1, -1, 1, -1, 1])
    assert result.energy == 6
    assert result.merit_factor == Fraction(169, 12)


def test_short_sequences_against_direct_sums():
    for n in range(2, 9):
        for seq in product((-1, 1), repeat=n):
            correlations = tuple(sum(a * b for a, b in zip(seq, seq[k:])) for k in range(1, n))
            energy = sum(c * c for c in correlations)
            result = verify_labs_sequence(seq)
            assert result.correlations == correlations
            assert result.energy == energy
            assert result.merit_factor == Fraction(n * n, 2 * energy)


@pytest.mark.parametrize("seq", [[], [1], [0, 1], [True, -1], [1.0, -1], ['1', -1], [1, 2]])
def test_labs_rejects_invalid_input(seq):
    with pytest.raises(ValueError):
        verify_labs_sequence(seq)


def construction(scale: int = 1, constant: bool = False) -> str:
    signs = [1] * 13 if constant else [1, 1, 1, 1, 1, -1, -1, 1, 1, -1, 1, -1, 1]
    return f"""
def solve(kind, size):
    if kind == 'golomb':
        return [{scale} * (2**i - 1) for i in range(size)]
    return {signs}[:size]
"""


def test_exact_target_scoring_and_direction() -> None:
    result = evaluate(construction())
    assert result["is_valid"] is True
    assert result["outputs"] == {
        "orders": [8, 9, 10], "lengths": [127, 255, 511],
        "n": 13, "energy": 6, "merit_factor": "169/12",
    }
    assert result["total_length"] == 893
    assert result["merit_factor"] == float(Fraction(169, 12))
    quality = (Fraction(28, 127) + Fraction(36, 255) + Fraction(45, 511) + 1) / 4
    assert result["quality"] == float(quality)
    assert evaluate(construction(scale=2))["quality"] < float(quality)
    assert evaluate(construction(constant=True))["quality"] < float(quality)


@pytest.mark.parametrize(
    "source,case",
    [
        ("solve = None", "load"),
        ("def solve(kind, size): raise RuntimeError", "golomb_4"),
        (construction(scale=10**9), "golomb_4"),
        (construction() + "\noriginal = solve\ndef solve(k, n):\n"
         "    return [] if (k, n) == ('labs', 5) else original(k, n)", "labs_5"),
    ],
)
def test_direct_evaluation_requires_valid_smoke(source: str, case: str) -> None:
    result = evaluate(source)
    assert result["is_valid"] is False
    assert result["quality"] == 0
    assert result["outputs"]["case"] == case


@pytest.fixture
def task(tmp_path: Path) -> tuple[CascadeEvaluator, str]:
    root = tmp_path / "task"
    report = scaffold_problem("golomb_labs", root)
    assert report.seed_count == 1
    stages = yaml.safe_load((root / "config.yaml").read_text(encoding="utf-8"))["eval_stages"]
    seed = (root / "initial_programs" / "seed.py").read_text(encoding="utf-8")
    return CascadeEvaluator(load_problem(root), stages=stages), seed


def test_scaffolded_seed_runs_both_stages(task: tuple[CascadeEvaluator, str]) -> None:
    evaluator, seed = task
    result = evaluator.evaluate(seed, None)
    assert result.is_valid, (result.error, result.stderr)
    smoke, targets = result.metadata["configured_stage_results"]
    assert [smoke["name"], targets["name"]] == ["smoke", "targets"]
    first = smoke["metadata"]["program_outputs"]["value"]
    assert first["orders"] == [4, 5] and first["n"] == 5
    last = targets["metadata"]["program_outputs"]["value"]
    assert last["orders"] == [8, 9, 10] and last["n"] == 13
    assert result.fitness == pytest.approx(evaluate(seed)["quality"])
    assert 0 < result.fitness < 1


@pytest.mark.parametrize(
    "size,bad,expected",
    [
        (4, "[0, 1, 2, 3]", ["smoke"]),
        (9, "[0] * size", ["smoke", "targets"]),
        (13, "[1] * 12", ["smoke", "targets"]),
        (13, "[True] * size", ["smoke", "targets"]),
    ],
)
def test_invalid_witness_stops_cascade(
    task: tuple[CascadeEvaluator, str], size: int, bad: str, expected: list[str]
) -> None:
    evaluator, seed = task
    source = seed + f"""
original = solve
def solve(kind, size):
    if size == {size}:
        return {bad}
    return original(kind, size)
"""
    result = evaluator.evaluate(source, None)
    assert not result.is_valid and result.fitness < 0
    stages = result.metadata["configured_stage_results"]
    assert [stage["name"] for stage in stages] == expected
    assert stages[-1]["passed"] is False
    assert stages[-1]["metrics"]["quality"] == 0
    assert evaluate(source)["is_valid"] is False
