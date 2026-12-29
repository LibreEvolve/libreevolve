"""Public API for bounded, exact Hadamard verification.

Keep the implementation in the self-contained validator so a scaffolded
problem uses the same checks without importing the source checkout.
"""

from libreevolve.problems.examples.hadamard_matrix.validate import (
    MAX_ORDER,
    HadamardResult,
    verify_hadamard as _verify_hadamard,
)

__all__ = ["MAX_ORDER", "HadamardResult", "verify_hadamard"]


def verify_hadamard(matrix: object, order: int) -> HadamardResult:
    """Check a supplied integer sign matrix without running a candidate.

    Invalid matrices or orders outside 1 through MAX_ORDER have no penalty.
    Otherwise the exact penalty counts both off-diagonal Gram triangles,
    and the skew condition is reported independently of orthogonality.
    """
    return _verify_hadamard(matrix, order)
