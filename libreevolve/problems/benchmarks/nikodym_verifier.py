"""Bounded exact verification of Nikodym sets over small prime fields.

This checks the finite-field definition only. It does not establish
optimality or certify a particular construction; extension fields are not
supported.
"""
from __future__ import annotations

from dataclasses import dataclass
from itertools import product
from typing import Sequence

MAX_COORDINATE_BITS = 1024
MAX_DIMENSION = 4
MAX_PRIME = 31
MAX_FIELD_POINTS = 100_000
MAX_LINE_WORK = 2_000_000


@dataclass(frozen=True)
class NikodymVerification:
    valid: bool
    issue: str = ""
    missing_point: tuple[int, ...] | None = None


def verify_nikodym(
    points: Sequence[Sequence[int]], prime: int, dimension: int
) -> NikodymVerification:
    """Check every ambient point has a punctured line in ``points``.

    Coordinates are reduced modulo ``prime`` and duplicate normalized points
    are rejected. Nonzero directions are represented up to scalar by making
    their first nonzero coordinate one.
    """
    if type(prime) is not int or not 2 <= prime <= MAX_PRIME:
        return NikodymVerification(False, "unsupported prime")
    if any(prime % divisor == 0 for divisor in range(2, int(prime**0.5) + 1)):
        return NikodymVerification(False, "modulus must be prime")
    if type(dimension) is not int or not 1 <= dimension <= MAX_DIMENSION:
        return NikodymVerification(False, "unsupported dimension")
    field_size = prime**dimension
    directions_count = (field_size - 1) // (prime - 1)
    if (
        field_size > MAX_FIELD_POINTS
        or field_size * directions_count * (prime - 1) > MAX_LINE_WORK
    ):
        return NikodymVerification(False, "enumeration limit exceeded")
    if not isinstance(points, (list, tuple)) or len(points) > field_size:
        return NikodymVerification(False, "points must be a bounded list or tuple")
    point_set: set[tuple[int, ...]] = set()
    for point in points:
        if (
            not isinstance(point, (list, tuple))
            or len(point) != dimension
            or any(type(value) is not int for value in point)
        ):
            return NikodymVerification(False, "invalid point")
        if any(value.bit_length() > MAX_COORDINATE_BITS for value in point):
            return NikodymVerification(False, "coordinate bit length limit exceeded")
        normalized = tuple(value % prime for value in point)
        if normalized in point_set:
            return NikodymVerification(False, "duplicate point")
        point_set.add(normalized)

    directions = []
    for vector in product(range(prime), repeat=dimension):
        first = next((value for value in vector if value), None)
        if first == 1:
            directions.append(vector)
    for x in product(range(prime), repeat=dimension):
        if not any(
            all(
                tuple(
                    (x[k] + t * direction[k]) % prime for k in range(dimension)
                )
                in point_set
                for t in range(1, prime)
            )
            for direction in directions
        ):
            return NikodymVerification(False, "missing point", x)
    return NikodymVerification(True)
