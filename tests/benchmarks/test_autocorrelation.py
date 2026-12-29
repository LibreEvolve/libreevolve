"""Offline tests for the exact autocorrelation benchmark."""

from fractions import Fraction as F
from pathlib import Path

import pytest

from libreevolve.problems.benchmarks.autocorrelation import validate
from libreevolve.problems.loader import load_problem


PROBLEM = Path(validate.__file__).parent


def candidate(mode: str, heights: str) -> str:
    return f"def mode(): return {mode!r}\ndef heights(): return {heights}\n"


def test_seed_loads_and_validates():
    seed = PROBLEM / "initial_programs" / "seed.py"
    problem = load_problem(PROBLEM)
    assert problem.initial_programs == [seed.read_text(encoding="utf-8")]
    result = validate.evaluate(problem.initial_programs[0])
    assert result["is_valid"] is True


def test_uniform_baseline_all_modes():
    expected = {
        "C1": (F(-2), F(2), F(1), F(4, 3)),
        "C2": (F(4, 3), F(2), F(1), F(4, 3)),
        "C3": (F(-1), F(2), F(1), F(4, 3)),
    }
    for mode, values in expected.items():
        result = validate.evaluate(candidate(mode, "[2]"))
        assert result["is_valid"]
        assert result["objective"] == pytest.approx(float(values[0]))


def test_nonuniform_c1_and_c2_exact_fixture():
    c1 = validate.evaluate(candidate("C1", "[1, 3]"))
    c2 = validate.evaluate(candidate("C2", "[1, 3]"))
    assert c1["is_valid"] and c1["objective"] == pytest.approx(-float(F(9, 4)))
    assert c2["is_valid"] and c2["objective"] == pytest.approx(float(F(37, 24)))


def test_c2_nonuniform_shape_improves_uniform_baseline():
    uniform = validate.evaluate(candidate("C2", "[2]"))
    shaped = validate.evaluate(candidate("C2", "[1, 3]"))
    assert shaped["objective"] > uniform["objective"]


def test_signed_c3_exact_fixture():
    result = validate.evaluate(candidate("C3", "[5, -1]"))
    assert result["is_valid"]
    expected = -(F(1) + F(5, 28) + F(25, 44))
    assert result["objective"] == pytest.approx(float(expected))


@pytest.mark.parametrize("code", [
    "invalid python !", "x=1", candidate("C1", "[]"),
    candidate("C1", "[3, -1]"), candidate("C2", "[3, -1]"),
    candidate("C3", "[1, 1]"), candidate("C1", "[1, 1]"),
    candidate("C4", "[2]"), candidate("C1", "[2.0]"),
    candidate("C1", "[True]"),
])
def test_malformed_degenerate_and_disallowed_signs_are_rejected(code):
    result = validate.evaluate(code)
    assert result["is_valid"] is False
    assert result["objective"] == 0
