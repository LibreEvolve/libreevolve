"""Exact verification of mutually orthogonal Latin squares.

This verifier checks supplied constructions; it does not search for them.
"""
from __future__ import annotations

from dataclasses import dataclass
from itertools import combinations
from numbers import Integral
from typing import Any


@dataclass(frozen=True)
class MOLSVerification:
    """Certification and the separate pair-coverage signal.

    ``pair_counts`` contains ``(first_index, second_index, distinct_pairs)``
    for each pair in input order. ``pair_coverage`` is the sum of those
    counts divided by the maximum possible sum. It is None when the input
    is invalid or contains only one square, so it is never a certificate.
    A single Latin square is valid by vacuous pairwise orthogonality.
    """

    valid: bool
    pair_counts: tuple[tuple[int, int, int], ...]
    pair_coverage: float | None
    issues: tuple[str, ...]


def verify_mols(squares: Any, order: int) -> MOLSVerification:
    """Verify nonempty squares of positive integer order, without coercion.

    Python and NumPy integer symbols are accepted; booleans, floats and
    strings are not. Malformed or non-Latin squares receive no pair score.
    """
    def reject(message: str) -> MOLSVerification:
        return MOLSVerification(False, (), None, (message,))

    if isinstance(order, bool) or not isinstance(order, Integral) or order <= 0:
        return reject("order must be a positive integer")
    order = int(order)
    try:
        matrices = [list(square) for square in squares]
    except TypeError:
        return reject("squares must be a collection of square arrays")
    if not matrices:
        return reject("at least one square is required")

    normalized: list[list[list[int]]] = []
    for index, square in enumerate(matrices):
        if len(square) != order:
            return reject(f"square {index} must have {order} rows")
        rows: list[list[int]] = []
        for row in square:
            try:
                values = list(row)
            except TypeError:
                return reject(f"square {index} has a non-row value")
            if len(values) != order:
                return reject(f"square {index} must have {order} columns")
            if any(isinstance(x, bool) or not isinstance(x, Integral) or not 0 <= x < order for x in values):
                return reject(f"square {index} has a non-integer or out-of-range symbol")
            rows.append([int(x) for x in values])
        if any(len(set(row)) != order for row in rows):
            return reject(f"square {index} has a non-permutation row")
        if any(len({rows[i][j] for i in range(order)}) != order for j in range(order)):
            return reject(f"square {index} has a non-permutation column")
        normalized.append(rows)

    counts = tuple(
        (a, b, len({(normalized[a][i][j], normalized[b][i][j])
                     for i in range(order) for j in range(order)}))
        for a, b in combinations(range(len(normalized)), 2)
    )
    issues = tuple(f"squares {a} and {b} are not orthogonal" for a, b, count in counts if count != order * order)
    coverage = sum(count for _, _, count in counts) / (len(counts) * order * order) if counts else None
    return MOLSVerification(not issues, counts, coverage, issues)
