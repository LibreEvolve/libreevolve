"""Exact two-dimensional star discrepancy for small rational point sets."""

from collections.abc import Iterable
from fractions import Fraction
from numbers import Rational


def star_discrepancy(points: Iterable[tuple[Rational, Rational]]) -> Fraction:
    """Return the exact star discrepancy of 1 to 64 points in [0, 1)^2.

    Coordinates must be rational numbers (integers and Fractions are accepted;
    floats and booleans are not). Duplicate points count with multiplicity.
    The input may be any iterable of pairs.
    """
    normalized = []
    for point in points:
        if len(normalized) == 64:
            raise ValueError("at most 64 points are supported")
        try:
            x, y = point
        except (TypeError, ValueError) as exc:
            raise ValueError("each point must have two coordinates") from exc
        if any(isinstance(v, bool) or not isinstance(v, Rational) for v in (x, y)):
            raise TypeError("coordinates must be rational numbers")
        x, y = (Fraction(int(v.numerator), int(v.denominator)) for v in (x, y))
        if not (0 <= x < 1 and 0 <= y < 1):
            raise ValueError("coordinates must lie in [0, 1)")
        normalized.append((x, y))
    if not normalized:
        raise ValueError("at least one point is required")

    xs = sorted({x for x, _ in normalized} | {Fraction(1)})
    ys = sorted({y for _, y in normalized} | {Fraction(1)})
    x_index = {x: i for i, x in enumerate(xs)}
    y_index = {y: i for i, y in enumerate(ys)}
    # The extra leading row and column make both strict and inclusive
    # prefix counts available without special cases, including coordinates 0.
    counts = [[0] * (len(ys) + 1) for _ in range(len(xs) + 1)]
    for x, y in normalized:
        counts[x_index[x] + 1][y_index[y] + 1] += 1
    result = Fraction(0)
    n = len(normalized)
    for i, x in enumerate(xs, 1):
        for j, y in enumerate(ys, 1):
            counts[i][j] += counts[i - 1][j] + counts[i][j - 1] - counts[i - 1][j - 1]
            area = x * y
            open_count = counts[i - 1][j - 1]
            closed_count = counts[i][j]
            result = max(result, area - Fraction(open_count, n),
                         Fraction(closed_count, n) - area)
    return result
