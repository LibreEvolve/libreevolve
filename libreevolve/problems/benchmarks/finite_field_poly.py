"""Bounded exact verification of monic polynomials over small prime fields.

Coefficients are in ascending order: ``[a0, a1, ..., 1]`` represents
``a0 + a1*x + ... + x**degree``. Degrees 1 through 31 and primes 2, 3,
5 are supported. Coefficients must be canonical Python integers, not bools.
No search or benchmark task is performed here.
"""
from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from itertools import islice
from typing import Literal


@dataclass(frozen=True)
class PolynomialVerification:
    """Classification and eligibility; malformed inputs have no weight."""

    status: Literal["invalid_input", "reducible", "irreducible", "primitive"]
    weight: int | None
    eligible: bool
    diagnostic: str = ""

    @property
    def irreducible(self) -> bool:
        return self.status in ("irreducible", "primitive")

    @property
    def primitive(self) -> bool:
        return self.status == "primitive"


# Distinct prime divisors of p**degree - 1, indexed by degree - 1.
# This finite table avoids unbounded integer factorization during verification.
_GROUP_FACTORS: dict[int, tuple[tuple[int, ...], ...]] = {
    2: (
        (),  # 1
        (3,),  # 2
        (7,),  # 3
        (3, 5),  # 4
        (31,),  # 5
        (3, 7),  # 6
        (127,),  # 7
        (3, 5, 17),  # 8
        (7, 73),  # 9
        (3, 11, 31),  # 10
        (23, 89),  # 11
        (3, 5, 7, 13),  # 12
        (8191,),  # 13
        (3, 43, 127),  # 14
        (7, 31, 151),  # 15
        (3, 5, 17, 257),  # 16
        (131071,),  # 17
        (3, 7, 19, 73),  # 18
        (524287,),  # 19
        (3, 5, 11, 31, 41),  # 20
        (7, 127, 337),  # 21
        (3, 23, 89, 683),  # 22
        (47, 178481),  # 23
        (3, 5, 7, 13, 17, 241),  # 24
        (31, 601, 1801),  # 25
        (3, 2731, 8191),  # 26
        (7, 73, 262657),  # 27
        (3, 5, 29, 43, 113, 127),  # 28
        (233, 1103, 2089),  # 29
        (3, 7, 11, 31, 151, 331),  # 30
        (2147483647,),  # 31
    ),
    3: (
        (2,),  # 1
        (2,),  # 2
        (2, 13),  # 3
        (2, 5),  # 4
        (2, 11),  # 5
        (2, 7, 13),  # 6
        (2, 1093),  # 7
        (2, 5, 41),  # 8
        (2, 13, 757),  # 9
        (2, 11, 61),  # 10
        (2, 23, 3851),  # 11
        (2, 5, 7, 13, 73),  # 12
        (2, 797161),  # 13
        (2, 547, 1093),  # 14
        (2, 11, 13, 4561),  # 15
        (2, 5, 17, 41, 193),  # 16
        (2, 1871, 34511),  # 17
        (2, 7, 13, 19, 37, 757),  # 18
        (2, 1597, 363889),  # 19
        (2, 5, 11, 61, 1181),  # 20
        (2, 13, 1093, 368089),  # 21
        (2, 23, 67, 661, 3851),  # 22
        (2, 47, 1001523179),  # 23
        (2, 5, 7, 13, 41, 73, 6481),  # 24
        (2, 11, 8951, 391151),  # 25
        (2, 398581, 797161),  # 26
        (2, 13, 109, 433, 757, 8209),  # 27
        (2, 5, 29, 547, 1093, 16493),  # 28
        (2, 59, 28537, 20381027),  # 29
        (2, 7, 11, 13, 31, 61, 271, 4561),  # 30
        (2, 683, 102673, 4404047),  # 31
    ),
    5: (
        (2,),  # 1
        (2, 3),  # 2
        (2, 31),  # 3
        (2, 3, 13),  # 4
        (2, 11, 71),  # 5
        (2, 3, 7, 31),  # 6
        (2, 19531),  # 7
        (2, 3, 13, 313),  # 8
        (2, 19, 31, 829),  # 9
        (2, 3, 11, 71, 521),  # 10
        (2, 12207031),  # 11
        (2, 3, 7, 13, 31, 601),  # 12
        (2, 305175781),  # 13
        (2, 3, 29, 449, 19531),  # 14
        (2, 11, 31, 71, 181, 1741),  # 15
        (2, 3, 13, 17, 313, 11489),  # 16
        (2, 409, 466344409),  # 17
        (2, 3, 7, 19, 31, 829, 5167),  # 18
        (2, 191, 6271, 3981071),  # 19
        (2, 3, 11, 13, 41, 71, 521, 9161),  # 20
        (2, 31, 379, 19531, 519499),  # 21
        (2, 3, 23, 67, 5281, 12207031),  # 22
        (2, 8971, 332207361361),  # 23
        (2, 3, 7, 13, 31, 313, 601, 390001),  # 24
        (2, 11, 71, 101, 251, 401, 9384251),  # 25
        (2, 3, 5227, 38923, 305175781),  # 26
        (2, 19, 31, 109, 271, 829, 4159, 31051),  # 27
        (2, 3, 13, 29, 449, 19531, 234750601),  # 28
        (2, 59, 35671, 22125996444329),  # 29
        (2, 3, 7, 11, 31, 61, 71, 181, 521, 1741, 7621),  # 30
        (2, 1861, 625552508473588471),  # 31
    ),}


def _trim(poly: list[int]) -> list[int]:
    while poly and poly[-1] == 0:
        poly.pop()
    return poly


def _remainder(poly: list[int], divisor: list[int], p: int) -> list[int]:
    poly = _trim(poly[:])
    inverse = pow(divisor[-1], -1, p)
    while len(poly) >= len(divisor):
        scale = poly[-1] * inverse % p
        offset = len(poly) - len(divisor)
        for i, value in enumerate(divisor):
            poly[offset + i] = (poly[offset + i] - scale * value) % p
        _trim(poly)
    return poly


def _multiply_mod(a: list[int], b: list[int], modulus: list[int], p: int) -> list[int]:
    if not a or not b:
        return []
    product = [0] * (len(a) + len(b) - 1)
    for i, left in enumerate(a):
        for j, right in enumerate(b):
            product[i + j] = (product[i + j] + left * right) % p
    return _remainder(product, modulus, p)


def _power_mod(base: list[int], exponent: int, modulus: list[int], p: int) -> list[int]:
    result = [1]
    while exponent:
        if exponent & 1:
            result = _multiply_mod(result, base, modulus, p)
        base = _multiply_mod(base, base, modulus, p)
        exponent //= 2
    return result


def _gcd(a: list[int], b: list[int], p: int) -> list[int]:
    while b:
        a, b = b, _remainder(a, b, p)
    if not a:
        return []
    inverse = pow(a[-1], -1, p)
    return [(value * inverse) % p for value in a]


def _subtract(a: list[int], b: list[int], p: int) -> list[int]:
    return _trim([
        ((a[i] if i < len(a) else 0) - (b[i] if i < len(b) else 0)) % p
        for i in range(max(len(a), len(b)))
    ])


def _prime_divisors(n: int) -> set[int]:
    factors: set[int] = set()
    divisor = 2
    while divisor * divisor <= n:
        if n % divisor == 0:
            factors.add(divisor)
            while n % divisor == 0:
                n //= divisor
        divisor += 1
    if n > 1:
        factors.add(n)
    return factors


def verify_polynomial(
    coefficients: Sequence[int], p: int, *, require_primitive: bool = False
) -> PolynomialVerification:
    """Classify a monic input and determine eligibility for the requested goal.

    Reducible inputs are never eligible. Irreducible inputs are eligible unless
    primitivity is required. A primitive input is always eligible. Invalid
    inputs return a diagnostic instead of entering the arithmetic routines.
    """
    def invalid(message: str) -> PolynomialVerification:
        return PolynomialVerification("invalid_input", None, False, message)

    if type(p) is not int or p not in (2, 3, 5):
        return invalid("p must be 2, 3, or 5")
    if type(require_primitive) is not bool:
        return invalid("require_primitive must be a boolean")
    if not isinstance(coefficients, Sequence) or isinstance(coefficients, (str, bytes, bytearray)):
        return invalid("coefficients must be a sequence")
    try:
        if isinstance(coefficients, memoryview) and coefficients.ndim != 1:
            return invalid("coefficients must be one-dimensional")
        length = len(coefficients)
    except (TypeError, ValueError):
        return invalid("coefficients must be readable")
    except OverflowError:
        return invalid("degree must be between 1 and 31")
    if not 2 <= length <= 32:
        return invalid("degree must be between 1 and 31")
    try:
        if isinstance(coefficients, memoryview):
            try:
                modulus = coefficients.tolist()
            except NotImplementedError:
                return invalid("unsupported coefficient format")
        else:
            modulus = list(islice(coefficients, length + 1))
    except (TypeError, ValueError, OverflowError):
        return invalid("coefficients must be readable")
    if not isinstance(coefficients, memoryview) and len(modulus) != length:
        return invalid("coefficient count differs from sequence length")
    if any(type(c) is not int or not 0 <= c < p for c in modulus):
        return invalid("coefficients must be canonical integers in the field")
    if modulus[-1] != 1:
        return invalid("polynomial must be monic")

    degree = len(modulus) - 1
    weight = sum(c != 0 for c in modulus)
    x = _remainder([0, 1], modulus, p)
    power = x
    checkpoints = {degree // q for q in _prime_divisors(degree)}
    for k in range(1, degree + 1):
        power = _power_mod(power, p, modulus, p)
        if k in checkpoints and _gcd(_subtract(power, x, p), modulus, p) != [1]:
            return PolynomialVerification("reducible", weight, False)
    if power != x:
        return PolynomialVerification("reducible", weight, False)

    # Zero has no multiplicative order, including in the degree-one field.
    if not x:
        return PolynomialVerification("irreducible", weight, not require_primitive)
    order = p**degree - 1
    primitive = all(
        _power_mod(x, order // factor, modulus, p) != [1]
        for factor in _GROUP_FACTORS[p][degree - 1]
    )
    if primitive:
        return PolynomialVerification("primitive", weight, True)
    return PolynomialVerification("irreducible", weight, not require_primitive)
