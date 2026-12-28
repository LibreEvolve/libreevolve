"""Bounded, exact checks for lattice sets avoiding convex polygons.

``verify_points`` accepts lists or tuples of integer coordinate pairs and
returns a validity verdict, a reason, and indices witnessing a violation when
applicable.  Empty-polygon mode is available only for pentagons.  The work
budget conservatively counts orientation operations before enumeration.
"""

from itertools import combinations
from math import comb
from typing import TypedDict

MAX_COORDINATE = 10**9
MAX_POINTS = 40
MAX_WORK = 250_000


Point = tuple[int, int]


class PointVerdict(TypedDict):
    """A violation has a reason and, when identifiable, input indices."""

    is_valid: bool
    reason: str | None
    witness: tuple[int, ...] | None


def _orientation(a: Point, b: Point, c: Point) -> int:
    return (b[0] - a[0]) * (c[1] - a[1]) - (b[1] - a[1]) * (c[0] - a[0])


def _hull(points: list[Point]) -> list[Point]:
    """Return the counterclockwise extreme vertices of a general-position set."""
    ordered = sorted(points)
    lower: list[Point] = []
    upper: list[Point] = []
    for point in ordered:
        while len(lower) >= 2 and _orientation(lower[-2], lower[-1], point) <= 0:
            lower.pop()
        lower.append(point)
    for point in reversed(ordered):
        while len(upper) >= 2 and _orientation(upper[-2], upper[-1], point) <= 0:
            upper.pop()
        upper.append(point)
    return lower[:-1] + upper[:-1]


def _invalid(reason: str, witness: tuple[int, ...] | None = None) -> PointVerdict:
    return {"is_valid": False, "reason": reason, "witness": witness}


def verify_points(
    points: object, k: int = 5, empty_only: bool = False
) -> PointVerdict:
    """Verify general position and absence of a convex k-gon, for k=4, 5, 6.

    In empty-only mode, reject only pentagons whose interior contains no other
    input point. General position ensures no other point lies on an edge.
    Witness indices refer to the input order. A set with fewer than k points
    passes the polygon condition vacuously, after general-position validation.
    """
    if type(k) is not int or k not in (4, 5, 6):
        return _invalid("k must be 4, 5 or 6")
    if type(empty_only) is not bool or (empty_only and k != 5):
        return _invalid("empty_only requires a boolean and k=5")
    if type(points) is not list and type(points) is not tuple:
        return _invalid("points must be a list or tuple")
    n = len(points)
    if n > MAX_POINTS:
        return _invalid("point limit exceeded")
    normalized: list[Point] = []
    for point in points:
        if type(point) not in (tuple, list) or len(point) != 2:
            return _invalid("expected coordinate pair")
        if any(type(value) is not int for value in point):
            return _invalid("coordinates must be integer")
        if any(abs(value) > MAX_COORDINATE for value in point):
            return _invalid("coordinate bound exceeded")
        normalized.append((point[0], point[1]))
    if len(set(normalized)) != n:
        return _invalid("duplicate points")
    # Monotone hull uses fewer than 4*k orientations; containment uses up
    # to k per outside point. Count all subsets, including non-convex ones.
    work = comb(n, 3) if n >= 3 else 0
    if n >= k:
        work += comb(n, k) * (4 * k + (k * (n - k) if empty_only else 0))
    if work > MAX_WORK:
        return _invalid("work limit exceeded")
    for triple in combinations(range(n), 3):
        if _orientation(*(normalized[i] for i in triple)) == 0:
            return _invalid("collinear triple", triple)
    for indices in combinations(range(n), k):
        hull = _hull([normalized[i] for i in indices])
        if len(hull) != k:
            continue
        if empty_only:
            selected = set(indices)
            if any(
                all(_orientation(hull[j], hull[(j + 1) % k], point) > 0 for j in range(k))
                for i, point in enumerate(normalized) if i not in selected
            ):
                continue
        return _invalid("convex polygon", indices)
    return {"is_valid": True, "reason": None, "witness": None}
