"""Pure, exact verification of cap sets in F_3^n for n = 4, 5, or 6.

Inputs are finite sequences of coordinate sequences. Coordinates must be
Python integers 0, 1 or 2 (booleans and floats are not integers here). The
empty set is a valid cap set. No search or benchmark execution is performed.
"""
from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from itertools import combinations, islice
from typing import TypeVar

Vector = tuple[int, ...]
Triple = tuple[Vector, Vector, Vector]
_Item = TypeVar("_Item")


@dataclass(frozen=True)
class CapSetVerification:
    """A verified size or, on failure, an issue and optionally a witness."""

    valid: bool
    size: int | None
    offending_triple: Triple | None
    issues: tuple[str, ...]


def _sequence(value: object) -> bool:
    return isinstance(value, Sequence) and not isinstance(value, (str, bytes, bytearray))


def _sequence_length(sequence: Sequence[object]) -> int | None:
    try:
        if isinstance(sequence, memoryview) and sequence.ndim != 1:
            return None
        return len(sequence)
    except Exception:
        # A caller-supplied sequence can raise while reporting its length.
        return None


def _read_sequence(sequence: Sequence[_Item], count: int) -> tuple[_Item, ...] | None:
    try:
        # Read one extra item to detect a sequence that understates its length.
        snapshot = tuple(islice(sequence, count + 1))
    except Exception:
        return None
    return snapshot if len(snapshot) == count else None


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
    point_count = _sequence_length(points)
    if point_count is None:
        return invalid("points must be a readable sequence of vectors with a usable length")
    ambient_size = 3 ** dimension
    if point_count > ambient_size:
        return invalid(f"point count exceeds ambient space size {ambient_size}")
    point_snapshot = _read_sequence(points, point_count)
    if point_snapshot is None:
        return invalid("points could not be read as a sequence of the reported length")

    vectors: set[Vector] = set()
    for index, point in enumerate(point_snapshot):
        if not _sequence(point) or _sequence_length(point) != dimension:
            return invalid(f"point {index} must have {dimension} coordinates")
        vector = _read_sequence(point, dimension)
        if vector is None:
            return invalid(f"point {index} must have {dimension} readable coordinates")
        if any(type(value) is not int or value not in (0, 1, 2) for value in vector):
            return invalid(f"point {index} must have exact ternary integer coordinates")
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
