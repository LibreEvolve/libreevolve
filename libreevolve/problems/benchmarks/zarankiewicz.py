"""Exact verification of oriented bipartite K_{s,t}-free constructions."""
from __future__ import annotations

from dataclasses import dataclass
from itertools import combinations
from typing import Literal


@dataclass(frozen=True)
class BipartiteVerification:
    """A verdict, a bounded diagnostic, and the independently counted edges.

    The count is unavailable if the matrix itself is malformed. A mismatched
    declared count is invalid input, even if the matrix contains a biclique.
    """

    valid: bool
    status: Literal["valid", "invalid_input", "forbidden_biclique"]
    diagnostic: str
    edge_count: int | None


def verify_bipartite_construction(
    matrix: object, m: object, n: object, s: object, t: object, edge_count: object
) -> BipartiteVerification:
    """Verify an m-by-n binary matrix and its declared edge count.

    Rows represent left vertices and columns right vertices. A forbidden
    K_{s,t} has s left vertices with at least t common right neighbors; the
    orientation is significant. Dimensions may be zero, but s and t must be
    positive. Matrices and rows must be lists or tuples of Python integers;
    booleans are not integers for this contract. Runtime can be combinatorial
    in m and s; this verifier is intended for finite, manageable constructions.
    """
    def invalid(message: str, count: int | None = None) -> BipartiteVerification:
        return BipartiteVerification(False, "invalid_input", message, count)

    if any(type(value) is not int for value in (m, n, s, t, edge_count)):
        return invalid("dimensions, parameters and edge count must be integers")
    assert isinstance(m, int) and isinstance(n, int)
    assert isinstance(s, int) and isinstance(t, int) and isinstance(edge_count, int)
    if m < 0 or n < 0 or s <= 0 or t <= 0 or edge_count < 0:
        return invalid("dimensions and edge count must be nonnegative; s and t must be positive")
    if not isinstance(matrix, (list, tuple)) or len(matrix) != m:
        return invalid("matrix must contain exactly m rows")

    rows: list[int] = []
    count = 0
    for row in matrix:
        if not isinstance(row, (list, tuple)) or len(row) != n:
            return invalid("each matrix row must contain exactly n entries")
        bits = 0
        for column, value in enumerate(row):
            if type(value) is not int or value not in (0, 1):
                return invalid("matrix entries must be binary integers")
            if value:
                bits |= 1 << column
                count += 1
        rows.append(bits)
    if count != edge_count:
        return invalid("declared edge count does not match matrix", count)

    if s <= m and t <= n:
        for selected in combinations(rows, s):
            common = selected[0]
            for row_bits in selected[1:]:
                common &= row_bits
                if common.bit_count() < t:
                    break
            if common.bit_count() >= t:
                return BipartiteVerification(
                    False, "forbidden_biclique", "matrix contains a forbidden K_{s,t}", count
                )
    return BipartiteVerification(True, "valid", "construction is K_{s,t}-free", count)
