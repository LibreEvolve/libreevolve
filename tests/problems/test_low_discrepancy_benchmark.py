from fractions import Fraction
from pathlib import Path
from random import Random
import subprocess
import sys

import numpy as np
import pytest

from libreevolve.cli_benchmarks import scaffold_problem
from libreevolve.core.evaluator import CascadeEvaluator
from libreevolve.problems.benchmarks.discrepancy import star_discrepancy
from libreevolve.problems.examples.low_discrepancy_seq import validate
from libreevolve.problems.examples.low_discrepancy_seq._star_discrepancy import (
    star_discrepancy as example_discrepancy,
)
from libreevolve.problems.examples.low_discrepancy_seq.initial_programs.seed import solve
from libreevolve.problems.loader import load_problem


def oracle(points):
    n = len(points)
    xs = {p[0] for p in points} | {Fraction(1)}
    ys = {p[1] for p in points} | {Fraction(1)}
    return max(
        max(x * y - Fraction(sum(a < x and b < y for a, b in points), n),
            Fraction(sum(a <= x and b <= y for a, b in points), n) - x * y)
        for x in xs for y in ys
    )


def radical_inverse(index, base):
    result = Fraction(0)
    factor = Fraction(1, base)
    while index:
        index, digit = divmod(index, base)
        result += digit * factor
        factor /= base
    return result


def test_known_values():
    half = Fraction(1, 2)
    assert star_discrepancy([(half, half)]) == Fraction(3, 4)
    grid = [(x, y) for x in (Fraction(1, 4), Fraction(3, 4))
            for y in (Fraction(1, 4), Fraction(3, 4))]
    assert star_discrepancy(grid) == Fraction(7, 16)
    assert star_discrepancy([(0, 0)]) == 1
    assert isinstance(star_discrepancy(grid), Fraction)


def test_standalone_implementation_matches_example_companion():
    # The standalone utility owns its implementation; the companion is copied
    # into scaffolded tasks, which may run without the installed package.
    assert star_discrepancy.__module__ == "libreevolve.problems.benchmarks.discrepancy"
    points = [(0, Fraction(1, 3)), (Fraction(1, 2), 0), (0, 0)]
    assert star_discrepancy(iter(points)) == example_discrepancy(iter(points))
    for scorer in (star_discrepancy, example_discrepancy):
        with pytest.raises(ValueError):
            scorer([])
        with pytest.raises(TypeError):
            scorer([(0.5, 0)])


def test_numpy_integer_fraction_parts():
    # A fresh process avoids Fraction's hash cache masking a NumPy denominator.
    subprocess.run(
        [sys.executable, "-c", "from fractions import Fraction; import numpy as np; "
         "from libreevolve.problems.benchmarks.discrepancy import star_discrepancy; "
         "x = Fraction(1, np.int64(2)); "
         "assert star_discrepancy([(x, x)]) == Fraction(3, 4)"],
        check=True,
    )
    half = Fraction(1, np.int64(2))
    assert star_discrepancy([(np.int64(0), half), (half, np.int64(0))]) == Fraction(3, 4)


def test_ties_and_boundaries():
    for points in [[(0, 0), (0, Fraction(1, 2))],
                   [(Fraction(1, 2), Fraction(1, 2))] * 3,
                   [(0, Fraction(1, 3)), (Fraction(1, 3), 0), (0, 0)]]:
        assert star_discrepancy(points) == oracle(points)


def test_seeded_exhaustive_comparison():
    random = Random(721)
    for n in range(1, 20):
        for _ in range(5):
            points = [(Fraction(random.randrange(8), 8),
                       Fraction(random.randrange(8), 8)) for _ in range(n)]
            assert star_discrepancy(points) == oracle(points)


def test_halton_better_than_cluster():
    halton = [(radical_inverse(i, 2), radical_inverse(i, 3)) for i in range(1, 17)]
    clustered = [(Fraction(i, 100), Fraction(i, 100)) for i in range(16)]
    assert star_discrepancy(halton) < star_discrepancy(clustered)


def test_maximum_size_and_iterator():
    points = [(Fraction(i, 64), Fraction(63 - i, 64)) for i in range(64)]
    assert star_discrepancy(iter(points)) == oracle(points)


@pytest.mark.parametrize('points', [[], [(1, 0)], [(0, 1)], [(-1, 0)],
                                   [(0, Fraction(-1, 2))], [(0,)], [(0, 0, 0)],
                                   [(0.5, 0)], [(True, 0)], [('0', 0)],
                                   [(0, 0)] * 65])
def test_invalid(points):
    with pytest.raises((TypeError, ValueError)):
        star_discrepancy(points)


def test_scaffolded_seed_runs_in_the_cascade(tmp_path: Path) -> None:
    destination = tmp_path / "task"
    report = scaffold_problem("low_discrepancy_seq", destination)
    assert report.seed_count == report.evaluator_contracts == 1
    problem = load_problem(destination)
    assert problem.primary_metric == "negative_star_discrepancy"
    result = CascadeEvaluator(problem).evaluate(problem.initial_programs[0], None)
    assert result.is_valid, (result.error, result.stderr)
    assert result.fitness >= 0
    expected = [oracle(solve(64)[:size]) for size in (16, 32, 64)]
    outputs = result.metadata["program_outputs"]["value"]
    assert outputs["reason"] is None
    assert [prefix["size"] for prefix in outputs["prefixes"]] == [16, 32, 64]
    assert [prefix["star_discrepancy"] for prefix in outputs["prefixes"]] == list(map(float, expected))
    assert not any(prefix["beats_halton"] for prefix in outputs["prefixes"])
    assert result.metrics["negative_star_discrepancy"] == float(-sum(expected) / 3)


def test_halton_matches_computed_baseline_for_all_prefixes() -> None:
    points = [(radical_inverse(i, 2), radical_inverse(i, 3)) for i in range(1, 65)]
    code = (
        "from fractions import Fraction\n"
        "def solve(n):\n"
        "    assert n == 64\n"
        f"    return {points!r}\n"
    )
    verdict = validate.evaluate(code)
    assert verdict["is_valid"]
    expected = [oracle(points[:size]) for size in (16, 32, 64)]
    assert verdict["negative_star_discrepancy"] == float(-sum(expected) / 3)
    assert expected[0] < oracle(solve(64)[:16])
    for size, prefix, score in zip((16, 32, 64), verdict["outputs"]["prefixes"], expected, strict=True):
        assert prefix == {
            "size": size,
            "star_discrepancy": float(score),
            "halton_star_discrepancy": float(score),
            "beats_halton": False,
        }


def test_float_coordinates_are_scored_as_exact_binary_rationals() -> None:
    verdict = validate.evaluate("def solve(n):\n    return ((0.1, 0.1),) * n")
    assert verdict["is_valid"]
    expected = oracle([(Fraction(0.1), Fraction(0.1))])
    assert verdict["negative_star_discrepancy"] == float(-expected)


@pytest.mark.parametrize(("expression", "reason"), [
    ("iter([(0, 0)] * n)", "malformed_sequence"),
    ("[(0, 0)] * (n - 1)", "wrong_point_count"),
    ("[(0, 0)] * (n + 1)", "wrong_point_count"),
    ("[(0, 0)] * (n - 1) + [(0,)]", "malformed_point"),
    ("[(0, 0)] * (n - 1) + [(0, 1)]", "coordinate_out_of_range"),
    ("[(-0.1, 0)] * n", "coordinate_out_of_range"),
    ("[(0, float('nan'))] * n", "invalid_coordinate"),
    ("[(0, float('inf'))] * n", "invalid_coordinate"),
    ("[(False, 0)] * n", "invalid_coordinate"),
])
def test_invalid_candidate_has_no_prefix_scores(expression: str, reason: str) -> None:
    verdict = validate.evaluate(f"def solve(n):\n    return {expression}\n")
    assert not verdict["is_valid"]
    assert verdict["outputs"] == {"reason": reason, "prefixes": []}
