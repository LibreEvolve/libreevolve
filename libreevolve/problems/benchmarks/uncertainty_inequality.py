"""Exact, internal C4 Fourier-invariant polynomial witness verification.

Use physicists' Hermite polynomials H_0=1, H_1=2r and
H_(n+1)=2r H_n-2n H_(n-1). With r=sqrt(2*pi)*x, the functions
H_n(r)*exp(-pi*x*x) are Fourier eigenfunctions. Only orders 4k have
eigenvalue +1. We expand P(r)=sum c_(4k) H_(4k)(r) as Q(t), t=r**2.

The caller supplies a rational t0 >= 0 and we prove Q(t)>=0 for every
real t>=t0. This certifies C4 <= t0/(2*pi), since the physical radius
squared is t0/(2*pi). The supplied radius need not be the largest root or
optimal. Coefficients and t0 are bounded exact integers or Fractions, not
floating-point approximations. No search or record comparison is performed.
"""

from dataclasses import dataclass
from fractions import Fraction
from typing import Mapping


_MAX_ORDER = 32
_MAX_BITS = 32


@dataclass(frozen=True)
class WitnessVerification:
    """Exact Q coefficients, scaled squared radius, and bound numerator over pi."""

    polynomial: tuple[Fraction, ...]
    radius_squared: Fraction
    bound_over_pi: Fraction


def _trim(p):
    p = list(p)
    while len(p) > 1 and not p[-1]:
        p.pop()
    return p


def _divide(a, b):
    a = _trim(a)
    b = _trim(b)
    if b == [0]:
        raise ZeroDivisionError
    quotient = [Fraction(0)] * max(1, len(a) - len(b) + 1)
    while a != [0] and len(a) >= len(b):
        power = len(a) - len(b)
        factor = a[-1] / b[-1]
        quotient[power] = factor
        for i, coefficient in enumerate(b):
            a[i + power] -= factor * coefficient
        a = _trim(a)
    return _trim(quotient), a


def _derivative(p):
    return _trim([i * p[i] for i in range(1, len(p))] or [Fraction(0)])


def _gcd(a, b):
    while b != [0]:
        _, remainder = _divide(a, b)
        a, b = b, remainder
    return [x / a[-1] for x in a]


def _evaluate(p, x):
    value = Fraction(0)
    for coefficient in reversed(p):
        value = value * x + coefficient
    return value


def _variations(values):
    signs = [1 if value > 0 else -1 for value in values if value]
    return sum(a != b for a, b in zip(signs, signs[1:]))


def _roots_after(p, start):
    """Sturm count for a square-free polynomial on the open interval (start, inf)."""
    if len(p) <= 1:
        return 0
    sequence = [p, _derivative(p)]
    while sequence[-1] != [0]:
        _, remainder = _divide(sequence[-2], sequence[-1])
        if remainder == [0]:
            break
        sequence.append([-value for value in remainder])
    return _variations([_evaluate(q, start) for q in sequence]) - _variations(
        [q[-1] for q in sequence]
    )


def _nonnegative_tail(polynomial, start):
    p = _trim([Fraction(x) for x in polynomial])
    if p == [0]:
        return True
    if p[-1] < 0:
        return False
    # Square-free decomposition: w/y has exactly the roots of multiplicity i.
    # With positive sign at infinity, any odd root strictly inside the tail
    # creates a negative interval; even roots and a root at the endpoint do not.
    common = _gcd(p, _derivative(p))
    w, _ = _divide(p, common)
    multiplicity = 1
    while len(w) > 1:
        y = _gcd(w, common)
        factor, _ = _divide(w, y)
        if multiplicity % 2 and _roots_after(factor, start):
            return False
        w = y
        common, _ = _divide(common, y)
        multiplicity += 1
    return True


def _rational(value):
    if type(value) not in (int, Fraction):
        raise ValueError("values must be exact integers or Fractions")
    value = Fraction(value)
    if value.numerator.bit_length() > _MAX_BITS or value.denominator.bit_length() > _MAX_BITS:
        raise ValueError("rational value exceeds the 32-bit limit")
    return value


def verify_witness(coefficients: Mapping[int, int | Fraction], radius_squared: int | Fraction) -> WitnessVerification:
    """Verify a nonzero witness on t >= radius_squared; raise ValueError on failure.

    Keys are Hermite orders 0,4,...,32. Values and radius_squared have
    numerator and denominator of at most 32 bits. The returned bound is
    ``bound_over_pi / pi``; radius_squared is in the scaled variable r, not x.
    """
    if not isinstance(coefficients, Mapping) or not coefficients:
        raise ValueError("coefficients must be a nonempty mapping")
    if any(type(n) is not int or n < 0 or n > _MAX_ORDER or n % 4 for n in coefficients):
        raise ValueError("Hermite orders must be multiples of four from 0 to 32")
    values = {n: _rational(value) for n, value in coefficients.items()}
    start = _rational(radius_squared)
    if start < 0:
        raise ValueError("radius squared must be nonnegative")

    previous, current = [Fraction(1)], [Fraction(0), Fraction(2)]
    expanded = [Fraction(0)] * (max(values) // 2 + 1)
    for n in range(max(values) + 1):
        h = previous if n == 0 else current
        if n in values:
            for power in range(0, len(h), 2):
                expanded[power // 2] += values[n] * h[power]
        if n:
            next_h = [Fraction(0)] + [2 * c for c in current]
            for power, c in enumerate(previous):
                next_h[power] -= 2 * n * c
            previous, current = current, next_h
    polynomial = _trim(expanded)
    if polynomial == [0] or polynomial[0] != 0:
        raise ValueError("witness must be nonzero and satisfy P(0)=0")
    if not _nonnegative_tail(polynomial, start):
        raise ValueError("witness is negative on the claimed tail")
    return WitnessVerification(tuple(polynomial), start, start / 2)
