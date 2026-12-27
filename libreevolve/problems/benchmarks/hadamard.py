"""Bounded, exact verification of supplied Hadamard matrices.

The input is a list or tuple of list or tuple rows of integer signs.  The
penalty counts both triangles of the Gram matrix. Invalid inputs have no
penalty; skew reports the additional matrix condition even for a near miss.
"""

from dataclasses import dataclass
from numbers import Integral

import numpy as np

MAX_ORDER = 256


@dataclass(frozen=True)
class HadamardResult:
    """Structural validity and independent exact properties of a matrix."""

    valid: bool
    orthogonal: bool
    penalty: int | None
    skew: bool

    @property
    def hadamard(self) -> bool:
        return self.valid and self.orthogonal

    @property
    def skew_hadamard(self) -> bool:
        return self.hadamard and self.skew


def verify_hadamard(matrix: object, order: int) -> HadamardResult:
    """Check an order-``order`` matrix, with orders bounded by MAX_ORDER.

    Only integer -1 and 1 entries are accepted, excluding booleans. Python
    integers are used for all arithmetic. Invalid orders or matrices return an
    invalid result rather than a misleading numerical score.
    """
    invalid = HadamardResult(False, False, None, False)
    if type(order) is not int or not 1 <= order <= MAX_ORDER:
        return invalid
    if not isinstance(matrix, (list, tuple)) or len(matrix) != order:
        return invalid
    rows: list[list[int]] = []
    for row in matrix:
        if not isinstance(row, (list, tuple)) or len(row) != order:
            return invalid
        if any(
            isinstance(x, bool)
            or not isinstance(x, Integral)
            or (isinstance(x, np.generic) and x.dtype.kind not in ("i", "u"))
            or x not in (-1, 1)
            for x in row
        ):
            return invalid
        rows.append([int(x) for x in row])

    penalty = 2 * sum(
        abs(sum(a * b for a, b in zip(rows[i], rows[j])))
        for i in range(order) for j in range(i + 1, order)
    )
    skew = all(
        rows[i][j] + rows[j][i] == (2 if i == j else 0)
        for i in range(order) for j in range(i, order)
    )
    return HadamardResult(True, penalty == 0, penalty, skew)
