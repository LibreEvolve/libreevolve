"""Standalone API for exact, bounded Schur sum-free partition verification.

The implementation lives in the bundled example's stdlib-only validator so
that the same check is also included in the CLI's pinned reference bundle.
"""

from libreevolve.problems.examples.schur_triples.validate import (
    MAX_N,
    TARGET_LENGTHS,
    SchurVerification,
    verify_partition,
)

__all__ = ["MAX_N", "TARGET_LENGTHS", "SchurVerification", "verify_partition"]
