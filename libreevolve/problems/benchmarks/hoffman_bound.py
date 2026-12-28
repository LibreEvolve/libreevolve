"""Exact Hoffman bounds for independently verified regular graphs.

The caller supplies a rational lower bound L for the least eigenvalue of the
adjacency matrix A. Exact symmetric elimination certifies A - L I is positive
semidefinite. A singular certificate also proves L is an eigenvalue, so L is
then the exact least eigenvalue; a nonsingular certificate is only a lower
bound. The Hoffman upper bound and its margin over the verified independence
fraction are exact fractions, including when that fraction is witness-based.
"""

from dataclasses import dataclass
from fractions import Fraction

from .regular_graph_indset import GraphVerification, verify_regular_graph


@dataclass(frozen=True)
class HoffmanScore:
    """Certificate and exact margin over the verified independence fraction."""

    verification: GraphVerification
    spectral_lower_bound: Fraction
    spectral_kind: str  # "exact" or "lower_bound"
    hoffman_bound: Fraction
    margin: Fraction


def _positive_semidefinite(matrix: list[list[Fraction]]) -> bool:
    """Certify PSD by symmetric Schur complements; return singularity.

    A zero diagonal in a PSD matrix forces its entire row to be zero. A
    negative diagonal or nonzero entry in a zero row proves non-PSD.
    """
    n = len(matrix)
    singular = False
    for k in range(n):
        pivot = matrix[k][k]
        if pivot < 0:
            raise ValueError("shifted adjacency matrix is not positive semidefinite")
        if pivot == 0:
            if any(matrix[k][j] != 0 for j in range(k + 1, n)):
                raise ValueError("shifted adjacency matrix is not positive semidefinite")
            singular = True
            continue
        for i in range(k + 1, n):
            for j in range(i, n):
                matrix[i][j] -= matrix[k][i] * matrix[k][j] / pivot
                matrix[j][i] = matrix[i][j]
    return singular


def score_hoffman_bound(
    adjacency: list[list[int]] | tuple[tuple[int, ...], ...],
    degree: int,
    spectral_lower_bound: Fraction | int | str,
    *,
    min_girth: int = 3,
    witness: list[int] | tuple[int, ...] | None = None,
) -> HoffmanScore:
    """Verify the graph and certify a rational spectral and Hoffman bound.

    The spectral input accepts an integer, Fraction, or Fraction-compatible
    string; floating-point inputs are rejected. Invalid claims raise ValueError.
    ``margin`` is the Hoffman upper bound minus the verified fraction; if the
    latter is witness-based, the margin is not the true gap to independence.
    """
    # Verify and score the same plain immutable rows, even when callers use
    # list or tuple subclasses with custom membership behavior.
    if isinstance(adjacency, (list, tuple)):
        adjacency = tuple(
            tuple(row) if isinstance(row, (list, tuple)) else row
            for row in adjacency
        )
    verification = verify_regular_graph(adjacency, degree, min_girth=min_girth, witness=witness)
    if type(spectral_lower_bound) not in (int, str, Fraction):
        raise ValueError("spectral lower bound must be an exact rational")
    try:
        lower = Fraction(spectral_lower_bound)
        # Fraction copies can retain fixed-width integers that overflow during elimination.
        lower = Fraction(int(lower.numerator), int(lower.denominator))
    except (ValueError, ZeroDivisionError, OverflowError) as exc:
        raise ValueError("spectral lower bound must be an exact rational") from exc
    n = len(adjacency)
    matrix = [[Fraction(int(j in adjacency[i])) - (lower if i == j else 0)
               for j in range(n)] for i in range(n)]
    singular = _positive_semidefinite(matrix)
    bound = -lower / (degree - lower)
    return HoffmanScore(verification, lower, "exact" if singular else "lower_bound",
                        bound, bound - verification.fraction)
