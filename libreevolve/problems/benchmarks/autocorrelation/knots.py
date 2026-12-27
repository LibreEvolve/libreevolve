"""Exact self-convolution of normalized rational step functions.

Heights describe equal intervals covering [-1/4, 1/4]. The returned knots
cover the self-convolution support [-1/2, 1/2], in increasing order. This
module supplies mathematical quantities, not benchmark scores.
"""

from collections.abc import Sequence
from dataclasses import dataclass
from fractions import Fraction
from numbers import Rational

# The direct coefficient convolution uses quadratic time.
MAX_INTERVALS = 4096


@dataclass(frozen=True)
class Convolution:
    knots: tuple[tuple[Fraction, Fraction], ...]
    minimum: Fraction
    maximum: Fraction
    sup_abs: Fraction
    integral_abs: Fraction
    integral_square: Fraction


def self_convolution(
    heights: Sequence[Rational], *, allow_negative: bool = False
) -> Convolution:
    """Return exact knots and integrals; reject non-rational or invalid inputs.

    Inputs must be a nonempty sequence of at most MAX_INTERVALS rational
    heights, with integral exactly one. Negative heights require an explicit
    opt-in. Floating point numbers and booleans are not rational inputs here.
    """
    if type(allow_negative) is not bool:
        raise TypeError("allow_negative must be a bool")
    if not isinstance(heights, Sequence):
        raise TypeError("heights must be a sequence")
    n = len(heights)
    if not 1 <= n <= MAX_INTERVALS:
        raise ValueError("invalid number of intervals")
    if any(isinstance(h, bool) or not isinstance(h, Rational) for h in heights):
        raise TypeError("heights must be rational numbers")
    # Rational components can be fixed-width integers, so normalize them first.
    values = tuple(Fraction(int(h.numerator), int(h.denominator)) for h in heights)
    if not allow_negative and any(h < 0 for h in values):
        raise ValueError("negative heights require allow_negative=True")
    width = Fraction(1, 2 * n)
    if sum(values) * width != 1:
        raise ValueError("step function integral must equal one")

    coefficients = [Fraction(0) for _ in range(2 * n - 1)]
    for i, left in enumerate(values):
        for j, right in enumerate(values):
            coefficients[i + j] += left * right
    ordinates = (Fraction(0), *(width * c for c in coefficients), Fraction(0))
    knots = tuple(
        (Fraction(-1, 2) + i * width, y) for i, y in enumerate(ordinates)
    )
    integral_abs = Fraction(0)
    integral_square = Fraction(0)
    for left, right in zip(ordinates, ordinates[1:]):
        integral_square += width * (left * left + left * right + right * right) / 3
        if left * right < 0:
            # Two triangles, split exactly at the rational zero.
            integral_abs += width * (left * left + right * right) / (
                2 * (abs(left) + abs(right))
            )
        else:
            integral_abs += width * (abs(left) + abs(right)) / 2
    minimum, maximum = min(ordinates), max(ordinates)
    return Convolution(
        knots, minimum, maximum, max(abs(minimum), abs(maximum)),
        integral_abs, integral_square,
    )
