"""A valid but clustered starting sequence."""

from fractions import Fraction


def solve(n: int) -> list[tuple[Fraction, Fraction]]:
    return [(Fraction(i, 256), Fraction(i, 256)) for i in range(n)]
