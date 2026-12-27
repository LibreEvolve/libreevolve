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
