from fractions import Fraction
from random import Random
import subprocess
import sys

import numpy as np
import pytest

from libreevolve.problems.benchmarks.discrepancy import star_discrepancy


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
