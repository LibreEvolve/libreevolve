"""Pure, exact verification of cap sets in F_3^n for n = 4, 5, or 6.

Inputs are finite sequences of coordinate sequences. Coordinates must be
Python integers 0, 1 or 2 (booleans and floats are not integers here). The
empty set is a valid cap set. No search or benchmark execution is performed.
"""
from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from itertools import combinations

Vector = tuple[int, ...]
Triple = tuple[Vector, Vector, Vector]


@dataclass(frozen=True)
class CapSetVerification:
    """A verified size or, on failure, an issue and optionally a witness."""

    valid: bool
    size: int | None
    offending_triple: Triple | None
    issues: tuple[str, ...]


def _sequence(value: object) -> bool:
    return isinstance(value, Sequence) and not isinstance(value, (str, bytes, bytearray))


def verify_cap_set(points: Sequence[Sequence[int]], dimension: int) -> CapSetVerification:
    """Check a set of vectors, returning the lexicographically first bad triple.

    All input is validated before looking for progressions. Inputs larger than
    the ambient space are rejected before inspecting their elements. A size is
    reported only when the complete set has passed verification.
    """
    def invalid(issue: str) -> CapSetVerification:
        return CapSetVerification(False, None, None, (issue,))

    if type(dimension) is not int or dimension not in (4, 5, 6):
        return invalid("dimension must be an integer from 4 through 6")
    if not _sequence(points):
        return invalid("points must be a sequence of vectors")
    if len(points) > 3 ** dimension:
        return invalid(f"point count exceeds ambient space size {3 ** dimension}")

    vectors: set[Vector] = set()
    for index, point in enumerate(points):
        if not _sequence(point) or len(point) != dimension:
            return invalid(f"point {index} must have {dimension} coordinates")
        if any(type(value) is not int or value not in (0, 1, 2) for value in point):
            return invalid(f"point {index} must have exact ternary integer coordinates")
        vector = tuple(point)
        if vector in vectors:
            return invalid(f"duplicate point at index {index}")
        vectors.add(vector)

    ordered = sorted(vectors)
    for first, second in combinations(ordered, 2):
        third = tuple((-a - b) % 3 for a, b in zip(first, second))
        if third in vectors:
            # With distinct points in F_3 the complement differs from both.
            triple: Triple = tuple(sorted((first, second, third)))  # type: ignore[assignment]
            return CapSetVerification(False, None, triple, ("three points form a progression",))
    return CapSetVerification(True, len(vectors), None, ())
