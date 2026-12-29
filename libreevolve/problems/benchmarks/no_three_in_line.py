"""Public API for the exact no-three-in-line verifier.

The implementation lives in the self-contained validator so scaffolded tasks
and pinned reference bundles run the same checks without package imports.
"""

from __future__ import annotations

from libreevolve.problems.examples.no_three_in_line.validate import (
    NoThreeInLineVerification,
    verify_no_three_in_line as _verify_no_three_in_line,
)

__all__ = ["NoThreeInLineVerification", "verify_no_three_in_line"]


def verify_no_three_in_line(points: object, n: object) -> NoThreeInLineVerification:
    """Verify a finite sequence of distinct integer points in an n by n grid.

    Empty constructions are valid. All coordinates and uniqueness are checked
    before scanning for collinearity. The scan uses O(k²) time and O(k) space.
    """
    return _verify_no_three_in_line(points, n)
