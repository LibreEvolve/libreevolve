"""Bounded, exact checks for lattice sets avoiding convex polygons.

``verify_points`` accepts a list or tuple of two-element lists or tuples
(including subclasses such as named tuples) of Python integers, not booleans.
It returns a validity verdict, a reason, and indices witnessing a violation when
applicable. Empty-polygon mode is available only for pentagons. The work
budget conservatively counts orientation operations before enumeration.
Training and separately staged reference verification use this same oracle
on the three public polygon-avoidance cases.
"""

from collections.abc import Iterable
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
    result = _check_points(points, k, empty_only)
    if isinstance(result, int):
        return {"is_valid": True, "reason": None, "witness": None}
    return result


def _check_points(points: object, k: int, empty_only: bool) -> int | PointVerdict:
    """Return the checked point count, or a verdict explaining rejection."""
    if not isinstance(points, (list, tuple)):
        return _invalid("points must be a list or tuple")
    if type(points) in (list, tuple) and len(points) > MAX_POINTS:
        return _invalid("point limit exceeded")
    normalized: list[Point] = []
    for point in points:
        if len(normalized) == MAX_POINTS:
            return _invalid("point limit exceeded")
        if not isinstance(point, (list, tuple)):
            return _invalid("expected coordinate pair")
        try:
            x, y = point
        except ValueError:
            return _invalid("expected coordinate pair")
        if any(not isinstance(value, int) or isinstance(value, bool) for value in (x, y)):
            return _invalid("coordinates must be integer")
        # Match the reference runner's JSON arrays and underlying integer values.
        pair = (int.__index__(x), int.__index__(y))
        if any(abs(value) > MAX_COORDINATE for value in pair):
            return _invalid("coordinate bound exceeded")
        normalized.append(pair)
    n = len(normalized)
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
    return n


class PolygonCase(TypedDict):
    k: int
    empty_only: bool


class EvaluationDetails(TypedDict):
    reason: str | None
    failed_case: int | None
    witness: tuple[int, ...] | None


class EvaluationResult(TypedDict):
    is_valid: bool
    mean_points: float
    outputs: EvaluationDetails


class ReferenceResult(TypedDict):
    is_valid: bool
    score: float
    reason: str | None


def reference_cases(_root: str) -> list[PolygonCase]:
    """The public cases used by both training and independent verification."""
    return [
        {"k": 5, "empty_only": False},
        {"k": 5, "empty_only": True},
        {"k": 6, "empty_only": False},
    ]


def _failed(
    reason: str, case: int | None = None, witness: tuple[int, ...] | None = None
) -> EvaluationResult:
    return {
        "is_valid": False,
        "mean_points": 0.0,
        "outputs": {"reason": reason, "failed_case": case, "witness": witness},
    }


def _score(cases: list[PolygonCase], outputs: Iterable[object]) -> EvaluationResult:
    total = 0
    for index, (case, points) in enumerate(zip(cases, outputs, strict=True)):
        checked = _check_points(points, k=case["k"], empty_only=case["empty_only"])
        if not isinstance(checked, int):
            return _failed(checked["reason"] or "invalid points", index, checked["witness"])
        if checked == 0:
            return _failed("empty construction", index)
        total += checked
    return {
        "is_valid": True,
        "mean_points": total / len(cases),
        "outputs": {"reason": None, "failed_case": None, "witness": None},
    }


def evaluate(code: str) -> EvaluationResult:
    """Evaluate the training cases, checking each output before the next call."""
    namespace: dict[str, object] = {"__name__": "_libreevolve_candidate"}
    try:
        exec(compile(code, "<candidate>", "exec"), namespace)  # noqa: S102
    except Exception as error:
        return _failed(f"candidate_load_failed:{type(error).__name__}")
    solve = namespace.get("solve")
    if not callable(solve):
        return _failed("missing_solve")
    cases = reference_cases("")
    try:
        return _score(cases, (solve(case.copy()) for case in cases))
    except Exception as error:
        return _failed(f"candidate_raised:{type(error).__name__}")


def reference_score(root: str, cases: object, outputs: object) -> ReferenceResult:
    """Score JSON outputs against the canonical public case order."""
    expected = reference_cases(root)
    if (
        type(cases) is not list
        or len(cases) != len(expected)
        or any(
            type(case) is not dict
            or type(case.get("k")) is not int
            or type(case.get("empty_only")) is not bool
            or case != canonical
            for case, canonical in zip(cases, expected, strict=True)
        )
        or type(outputs) is not list
        or len(outputs) != len(expected)
    ):
        return {"is_valid": False, "score": 0.0, "reason": "unexpected public cases or outputs"}
    verdict = _score(expected, outputs)
    return {
        "is_valid": verdict["is_valid"],
        "score": verdict["mean_points"],
        "reason": verdict["outputs"]["reason"],
    }
