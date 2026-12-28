"""Bounded, exact verification of supplied Hadamard matrices.

The input is a built-in list or tuple of built-in list or tuple rows of integer signs.  The
penalty counts both triangles of the Gram matrix. Invalid inputs have no
penalty; skew reports the additional matrix condition even for a near miss.
"""

from dataclasses import dataclass

import numpy as np

MAX_ORDER = 256
_NUMPY_INTEGER_TYPES = tuple(np.dtype(code).type for code in np.typecodes["AllInteger"])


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

    Entries must be -1 or 1, stored as Python integers (excluding booleans)
    or built-in NumPy signed or unsigned integer scalars. All arithmetic uses
    Python integers. Invalid orders or matrices return an invalid result.
    """
    invalid = HadamardResult(False, False, None, False)
    if type(order) is not int or not 1 <= order <= MAX_ORDER:
        return invalid
    if (type(matrix) is not list and type(matrix) is not tuple) or len(matrix) != order:
        return invalid
    rows: list[list[int]] = []
    for row in matrix:
        if (type(row) is not list and type(row) is not tuple) or len(row) != order:
            return invalid
        normalized = []
        for x in row:
            # Read the stored integer without calling subclass conversion hooks.
            kind = type(x)
            if kind is not bool and issubclass(kind, int):
                value = int.__index__(x)
            elif any(kind is scalar for scalar in _NUMPY_INTEGER_TYPES):
                value = int(x)
            else:
                return invalid
            if value not in (-1, 1):
                return invalid
            normalized.append(value)
        rows.append(normalized)

    penalty = 2 * sum(
        abs(sum(a * b for a, b in zip(rows[i], rows[j])))
        for i in range(order) for j in range(i + 1, order)
    )
    skew = all(
        rows[i][j] + rows[j][i] == (2 if i == j else 0)
        for i in range(order) for j in range(i, order)
    )
    return HadamardResult(True, penalty == 0, penalty, skew)
