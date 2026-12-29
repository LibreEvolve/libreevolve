"""Self-contained exact checker and scorer for no-three-in-line constructions."""

from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from math import gcd


_GRID_SIZES = (8, 12, 16)
_TEXT_AND_BINARY_TYPES = (str, bytes, bytearray, memoryview)


@dataclass(frozen=True)
class NoThreeInLineVerification:
    """A verified cardinality or the indices of a collinear triple.

    Invalid input has neither a count nor a conflict and includes an issue.
    Triple indices refer to the input order; the first collision in anchor and
    point order is returned, so repeated checks of the same input are stable.
    """

    valid: bool
    count: int | None
    first_conflict: tuple[int, int, int] | None
    issues: tuple[str, ...]


def verify_no_three_in_line(points: object, n: object) -> NoThreeInLineVerification:
    """Verify a finite sequence of distinct integer points in an n by n grid.

    Empty constructions are valid. All coordinates and uniqueness are checked
    before scanning for collinearity. The scan uses O(k²) time and O(k) space.
    """
    def invalid(issue: str) -> NoThreeInLineVerification:
        return NoThreeInLineVerification(False, None, None, (issue,))

    if type(n) is not int or n not in _GRID_SIZES:
        return invalid("grid size must be 8, 12 or 16")
    if not isinstance(points, Sequence) or isinstance(points, _TEXT_AND_BINARY_TYPES):
        return invalid("points must be a sequence of coordinate pairs")

    parsed: list[tuple[int, int]] = []
    seen: set[tuple[int, int]] = set()
    for index, point in enumerate(points):
        if (
            not isinstance(point, Sequence)
            or isinstance(point, _TEXT_AND_BINARY_TYPES)
            or len(point) != 2
        ):
            return invalid(f"point {index} must be a coordinate pair")
        x, y = point
        if type(x) is not int or type(y) is not int:
            return invalid(f"point {index} coordinates must be integers")
        if not (0 <= x < n and 0 <= y < n):
            return invalid(f"point {index} is out of bounds")
        if (x, y) in seen:
            return invalid(f"point {index} is a duplicate")
        seen.add((x, y))
        parsed.append((x, y))

    for i, (x, y) in enumerate(parsed):
        directions: dict[tuple[int, int], int] = {}
        for j in range(i + 1, len(parsed)):
            dx, dy = parsed[j][0] - x, parsed[j][1] - y
            divisor = gcd(dx, dy)
            dx, dy = dx // divisor, dy // divisor
            if dx < 0 or (dx == 0 and dy < 0):
                dx, dy = -dx, -dy
            direction = (dx, dy)
            if direction in directions:
                triple = (i, directions[direction], j)
                return NoThreeInLineVerification(False, None, triple, ("collinear points",))
            directions[direction] = j
    return NoThreeInLineVerification(True, len(parsed), None, ())


def _invalid(reason: str, n: int | None = None) -> dict:
    return {
        "is_valid": False,
        "point_count": 0,
        "outputs": {"reason": reason, "grid_size": n},
    }


def _score(placements: Iterable[object]) -> dict:
    """Check each grid before requesting the next, retaining only verified counts."""
    counts = []
    for n, points in zip(_GRID_SIZES, placements, strict=True):
        if type(points) not in (list, tuple) or any(type(p) not in (list, tuple) for p in points):
            return _invalid("expected a list of pairs", n)
        result = verify_no_three_in_line(points, n)
        if result.count is None:
            return _invalid(result.issues[0], n)
        counts.append(result.count)
    return {
        "is_valid": True,
        "point_count": sum(counts),
        "outputs": {"reason": None, "counts": counts},
    }


def evaluate(code: str) -> dict:
    """Evaluate the solver on the public grids in the search subprocess."""
    namespace: dict = {"__name__": "_libreevolve_candidate"}
    try:
        exec(compile(code, "<candidate>", "exec"), namespace)  # noqa: S102
        solve = namespace.get("solve")
        if not callable(solve):
            return _invalid("missing_solve")
        return _score(solve(n) for n in _GRID_SIZES)
    except (Exception, SystemExit) as error:
        return _invalid(f"candidate_raised:{type(error).__name__}")


def reference_cases(root: str) -> list[int]:
    return list(_GRID_SIZES)


def reference_score(root: str, cases: list[int], outputs: list[object]) -> dict:
    """Score only a complete set of answers to the original public cases."""
    if (
        type(cases) is not list
        or any(type(n) is not int for n in cases)
        or cases != list(_GRID_SIZES)
        or type(outputs) is not list
        or len(outputs) != len(_GRID_SIZES)
    ):
        return {"is_valid": False, "score": 0, "reason": "malformed_output"}
    verdict = _score(outputs)
    return {
        "is_valid": verdict["is_valid"],
        "score": verdict["point_count"],
        "reason": verdict["outputs"]["reason"],
    }
