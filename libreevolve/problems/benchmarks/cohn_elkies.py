"""Internal exact sign checks for rational radial Fourier eigenfunctions.

Polynomials use ascending powers of x = 2*pi*r**2.  The cutoff is an exact
rational value of x, not a radius.  No density score is computed here.
"""
from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from fractions import Fraction

Polynomial = tuple[Fraction, ...]
Rational = int | Fraction


@dataclass(frozen=True)
class SignVerification:
    """Status is valid, invalid, or inconclusive (the budget was exhausted)."""

    status: str
    reason: str


def _trim(p: Sequence[Fraction]) -> Polynomial:
    values = list(p)
    while len(values) > 1 and values[-1] == 0:
        values.pop()
    return tuple(values)


def _derivative(p: Polynomial) -> Polynomial:
    return _trim([i * p[i] for i in range(1, len(p))] or [Fraction(0)])


def _remainder(p: Polynomial, q: Polynomial) -> Polynomial:
    remainder = list(_trim(p))
    while len(remainder) >= len(q) and any(remainder):
        factor = remainder[-1] / q[-1]
        shift = len(remainder) - len(q)
        for i, value in enumerate(q):
            remainder[i + shift] -= factor * value
        remainder = list(_trim(remainder))
    return tuple(remainder)


def _evaluate(p: Polynomial, x: Fraction) -> Fraction:
    value = Fraction(0)
    for coefficient in reversed(p):
        value = value * x + coefficient
    return value


def _side_sign(p: Polynomial, x: Fraction, direction: int) -> int:
    """Sign immediately to the given side, including at polynomial roots."""
    order = 0
    while any(p):
        value = _evaluate(p, x)
        if value:
            return (1 if value > 0 else -1) * (direction ** order)
        p = _derivative(p)
        order += 1
    return 0


def _variations(sturm: Sequence[Polynomial], x: Fraction, direction: int) -> int:
    signs = [_side_sign(p, x, direction) for p in sturm]
    signs = [s for s in signs if s]
    return sum(a != b for a, b in zip(signs, signs[1:]))


def _nonnegative_on_halfline(
    polynomial: Sequence[Fraction], start: Fraction, max_intervals: int
) -> str:
    """Certify a rational polynomial on [start, infinity) by Sturm isolation."""
    p = _trim(polynomial)
    if not any(p):
        return "valid"
    if p[-1] < 0 or _evaluate(p, start) < 0:
        return "invalid"
    if len(p) == 1:
        return "valid"
    sturm = [p, _derivative(p)]
    while any(sturm[-1]):
        remainder = _remainder(sturm[-2], sturm[-1])
        if not any(remainder):
            break
        sturm.append(tuple(-v for v in remainder))
    # Cauchy's bound puts every root strictly below this rational endpoint.
    bound = 1 + max(abs(c / p[-1]) for c in p[:-1])
    end = max(start + 1, bound + 1)
    intervals = [(start, end)]
    splits = 0
    while intervals:
        left, right = intervals.pop()
        if _side_sign(p, left, 1) < 0 or _side_sign(p, right, -1) < 0:
            return "invalid"
        roots = _variations(sturm, left, 1) - _variations(sturm, right, -1)
        # With at most one distinct interior root and positive one-sided
        # endpoint signs, continuity excludes a negative interval.
        if roots <= 1:
            continue
        if splits >= max_intervals:
            return "inconclusive"
        middle = (left + right) / 2
        if _evaluate(p, middle) < 0:
            return "invalid"
        intervals.extend(((left, middle), (middle, right)))
        splits += 1
    return "valid"


def _laguerre_factors(
    coefficients: Sequence[Fraction], dimension: int
) -> tuple[Polynomial, Polynomial]:
    """Return f and Fourier polynomial factors via the Laguerre recurrence."""
    alpha = dimension // 2 - 1
    count = len(coefficients)
    normal = [Fraction(0)] * count
    fourier = [Fraction(0)] * count
    previous = (Fraction(0),)
    current = (Fraction(1),)
    for k, coefficient in enumerate(coefficients):
        for i, value in enumerate(current):
            normal[i] += coefficient * value
            fourier[i] += (-1 if k % 2 else 1) * coefficient * value
        if k + 1 == count:
            break
        nxt = [Fraction(0)] * (len(current) + 1)
        for i, value in enumerate(current):
            nxt[i] += (2 * k + alpha + 1) * value
            nxt[i + 1] -= value
        for i, value in enumerate(previous):
            nxt[i] -= (k + alpha) * value
        previous, current = current, tuple(v / (k + 1) for v in nxt)
    return _trim(normal), _trim(fourier)


def _bounded_rational(value: object) -> Fraction | None:
    if type(value) not in (int, Fraction):
        return None
    # Fraction can retain fixed-width integers, including NumPy scalars.
    result = Fraction(int(value.numerator), int(value.denominator))
    if result.numerator.bit_length() > 256 or result.denominator.bit_length() > 256:
        return None
    return result


def verify_signs(
    coefficients: list[Rational] | tuple[Rational, ...], dimension: int, cutoff: Rational,
    *, max_intervals: int = 4096
) -> SignVerification:
    """Verify f(0), Fourier f(0)>0, f<=0 beyond cutoff, Fourier f>=0.

    Coefficients and cutoff must be exact bounded ints or Fractions; at most
    33 coefficients are accepted. The cutoff is x = 2*pi*r0**2. Subdivision
    is bounded independently for each polynomial; exhaustion is inconclusive.
    """
    if type(dimension) is not int or dimension not in (4, 8, 24):
        return SignVerification("invalid", "unsupported dimension")
    if (not isinstance(coefficients, (list, tuple)) or not coefficients
            or len(coefficients) > 33):
        return SignVerification("invalid", "coefficients must be bounded rationals")
    normalized = []
    for coefficient in coefficients:
        value = _bounded_rational(coefficient)
        if value is None:
            return SignVerification("invalid", "coefficients must be bounded rationals")
        normalized.append(value)
    start = _bounded_rational(cutoff)
    if start is None or start < 0:
        return SignVerification("invalid", "cutoff must be a nonnegative bounded rational")
    if type(max_intervals) is not int or not 0 <= max_intervals <= 4096:
        return SignVerification("invalid", "invalid subdivision budget")
    normal, fourier = _laguerre_factors(normalized, dimension)
    if normal[0] <= 0 or fourier[0] <= 0:
        return SignVerification("invalid", "both values at the origin must be positive")
    results = (
        _nonnegative_on_halfline(tuple(-c for c in normal), start, max_intervals),
        _nonnegative_on_halfline(fourier, Fraction(0), max_intervals),
    )
    if "invalid" in results:
        return SignVerification("invalid", "a required polynomial sign fails")
    if "inconclusive" in results:
        return SignVerification("inconclusive", "root isolation budget exhausted")
    return SignVerification("valid", "both half-line signs certified")
