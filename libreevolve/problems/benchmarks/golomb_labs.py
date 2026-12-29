"""Exact Golomb and LABS verifier API.

The implementation lives in the standalone validator so scaffolded tasks and
library callers use the same checks without requiring package imports in the
validator subprocess. Invalid inputs raise ValueError; both require size >= 2.
"""

from libreevolve.problems.examples.golomb_labs.validate import (
    GolombVerification,
    LabsVerification,
    verify_golomb_ruler,
    verify_labs_sequence,
)

__all__ = [
    "GolombVerification",
    "LabsVerification",
    "verify_golomb_ruler",
    "verify_labs_sequence",
]
