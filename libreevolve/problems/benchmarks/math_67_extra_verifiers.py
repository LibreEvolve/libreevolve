"""Bounded exact checks for Sidon sets and prime-field Kakeya sets.

These generic construction checks do not establish optimality or certify any
particular catalog instance. Kakeya coordinates are reduced modulo the prime;
repeated points after reduction are rejected. Diagnostics use input order for
Sidon witnesses and lexicographic order for missing directions.
"""
from __future__ import annotations

from dataclasses import dataclass
from itertools import product
from typing import Sequence

MAX_SIDON_ELEMENTS = 1024
MAX_SIDON_BITS = 1024
# Allow one carry bit for addition and one sign bit.
_SIDON_KEY_BYTES = (MAX_SIDON_BITS + 2 + 7) // 8
MAX_COORDINATE_BITS = 1024
MAX_DIMENSION = 4
MAX_PRIME = 31
MAX_FIELD_POINTS = 100_000
MAX_LINE_WORK = 2_000_000


@dataclass(frozen=True)
class SidonVerification:
    valid: bool
    issue: str = ""
    # Two index pairs and their common sum.
    collision: tuple[tuple[int, int], tuple[int, int], int] | None = None
    duplicate: tuple[int, int] | None = None


@dataclass(frozen=True)
class KakeyaVerification:
    valid: bool
    issue: str = ""
    missing_direction: tuple[int, ...] | None = None


def verify_sidon(elements: Sequence[int]) -> SidonVerification:
    """Check distinct integers and unordered sums, diagonals included.

    Each integer's magnitude is limited to 1024 bits, so even at the element
    limit the stored sums have at most 1025 bits each.
    """
    if not isinstance(elements, (list, tuple)) or len(elements) > MAX_SIDON_ELEMENTS:
        return SidonVerification(False, "elements must be a bounded list or tuple")
    # Integer keys can all hash alike when inputs are multiples of the
    # integer hash modulus. Hash the signed bytes of both elements and sums.
    seen: dict[bytes, int] = {}
    for i, value in enumerate(elements):
        if type(value) is not int:
            return SidonVerification(False, "elements must be integers")
        if value.bit_length() > MAX_SIDON_BITS:
            return SidonVerification(False, "element bit length limit exceeded")
        key = value.to_bytes(_SIDON_KEY_BYTES, "big", signed=True)
        if key in seen:
            return SidonVerification(False, "duplicate element", duplicate=(seen[key], i))
        seen[key] = i
    sums: dict[bytes, tuple[int, int]] = {}
    for i, a in enumerate(elements):
        for j in range(i, len(elements)):
            total = a + elements[j]
            key = total.to_bytes(_SIDON_KEY_BYTES, "big", signed=True)
            if key in sums:
                return SidonVerification(False, "repeated sum", (sums[key], (i, j), total))
            sums[key] = (i, j)
    return SidonVerification(True)


def verify_kakeya(points: Sequence[Sequence[int]], prime: int, dimension: int) -> KakeyaVerification:
    """Check for a complete affine line in every direction over a small prime field.

    Bounds on field size and worst-case enumeration work are checked before
    constructing point or direction tables. Composite and extension fields are
    unsupported. Each nonzero direction is scaled to make its first nonzero
    coordinate one. Coordinate magnitudes are limited to 1024 bits before
    reduction modulo the prime.
    """
    if type(prime) is not int or not 2 <= prime <= MAX_PRIME:
        return KakeyaVerification(False, "unsupported prime")
    if any(prime % divisor == 0 for divisor in range(2, int(prime**0.5) + 1)):
        return KakeyaVerification(False, "modulus must be prime")
    if type(dimension) is not int or not 1 <= dimension <= MAX_DIMENSION:
        return KakeyaVerification(False, "unsupported dimension")
    field_size = prime**dimension
    directions_count = (field_size - 1) // (prime - 1)
    if field_size > MAX_FIELD_POINTS or field_size * directions_count * prime > MAX_LINE_WORK:
        return KakeyaVerification(False, "enumeration limit exceeded")
    if not isinstance(points, (list, tuple)) or len(points) > field_size:
        return KakeyaVerification(False, "points must be a bounded list or tuple")
    point_set: set[tuple[int, ...]] = set()
    for point in points:
        if (not isinstance(point, (list, tuple)) or len(point) != dimension
                or any(type(value) is not int for value in point)):
            return KakeyaVerification(False, "invalid point")
        if any(value.bit_length() > MAX_COORDINATE_BITS for value in point):
            return KakeyaVerification(False, "coordinate bit length limit exceeded")
        normalized = tuple(value % prime for value in point)
        if normalized in point_set:
            return KakeyaVerification(False, "duplicate point")
        point_set.add(normalized)
    directions = []
    for vector in product(range(prime), repeat=dimension):
        first = next((value for value in vector if value), None)
        if first == 1:
            directions.append(vector)
    bases = sorted(point_set)
    for direction in directions:
        if not any(
            all(tuple((base[k] + t * direction[k]) % prime for k in range(dimension)) in point_set
                for t in range(prime))
            for base in bases
        ):
            return KakeyaVerification(False, "missing direction", direction)
    return KakeyaVerification(True)
