"""Independent exact verifier for no-three-in-line grid constructions.

The grid has coordinates in ``range(n)`` on both axes, for n=8, 12 or 16.
This module checks supplied points only; it does not run or select candidates.
"""
from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from math import gcd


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

    if type(n) is not int or n not in (8, 12, 16):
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
