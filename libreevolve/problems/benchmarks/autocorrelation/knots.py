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


@dataclass(frozen=True)
class SignedC3Comparison:
    earlier: Fraction
    corrected: Fraction
    earlier_indices: tuple[int, ...]
    corrected_indices: tuple[int, ...]


def _rational_heights(heights: Sequence[Rational]) -> tuple[Fraction, ...]:
    if not isinstance(heights, Sequence):
        raise TypeError("heights must be a sequence")
    if not 1 <= len(heights) <= MAX_INTERVALS:
        raise ValueError("invalid number of intervals")
    if any(isinstance(h, bool) or not isinstance(h, Rational) for h in heights):
        raise TypeError("heights must be rational numbers")
    # Rational components can be fixed-width integers, so normalize them first.
    return tuple(Fraction(int(h.numerator), int(h.denominator)) for h in heights)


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
    values = _rational_heights(heights)
    n = len(values)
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


def compare_signed_c3(heights: Sequence[Rational]) -> SignedC3Comparison:
    """Compare both signed C3 conventions on one unit-integral convolution.

    ThetaEvolve describes the earlier quantity as the absolute value of the
    maximum sample. The corrected quantity is the maximum absolute sample.
    Indices count the interior samples from zero in increasing knot order.
    """
    values = _rational_heights(heights)
    total = sum(values, Fraction(0))
    if total == 0:
        raise ValueError("signed C3 is undefined without a nonzero sum of heights")

    scale = 2 * len(values) / total
    normalized = tuple(height * scale for height in values)
    convolution = self_convolution(normalized, allow_negative=True)
    samples = tuple(y for _, y in convolution.knots[1:-1])
    signed_maximum = max(samples)
    corrected = max(map(abs, samples))
    return SignedC3Comparison(
        earlier=abs(signed_maximum),
        corrected=corrected,
        earlier_indices=tuple(i for i, y in enumerate(samples) if y == signed_maximum),
        corrected_indices=tuple(i for i, y in enumerate(samples) if abs(y) == corrected),
    )
