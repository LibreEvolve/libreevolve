"""Exact verification of mutually orthogonal Latin squares.

This verifier checks supplied constructions; it does not search for them.
"""
from __future__ import annotations

from collections.abc import Mapping, Set
from dataclasses import dataclass
from itertools import combinations
from numbers import Integral
from typing import Any

import numpy as np


def _is_integer(value: Any) -> bool:
    return (not isinstance(value, bool) and isinstance(value, Integral)
            and (not isinstance(value, np.generic) or value.dtype.kind in "iu"))


def _is_unordered(value: Any) -> bool:
    return isinstance(value, (Mapping, Set))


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
    strings are not. Each square may use its own alphabet of integer symbols.
    Malformed or non-Latin squares receive no pair score.
    """
    def reject(message: str) -> MOLSVerification:
        return MOLSVerification(False, (), None, (message,))

    if not _is_integer(order) or order <= 0:
        return reject("order must be a positive integer")
    order = int(order)
    if _is_unordered(squares):
        return reject("squares must be an ordered collection of square arrays")
    try:
        matrices = iter(squares)
    except TypeError:
        return reject("squares must be a collection of square arrays")

    normalized: list[list[list[int]]] = []
    for index, square in enumerate(matrices):
        if _is_unordered(square):
            return reject(f"square {index} must be an ordered collection of rows")
        try:
            square = iter(square)
        except TypeError:
            return reject(f"square {index} must be a collection of rows")
        rows: list[list[int]] = []
        for row_index, row in enumerate(square):
            if row_index >= order:
                return reject(f"square {index} has the wrong number of rows")
            if _is_unordered(row):
                return reject(f"square {index} has an unordered row")
            try:
                row = iter(row)
            except TypeError:
                return reject(f"square {index} has a non-row value")
            values = []
            for value in row:
                if len(values) >= order:
                    return reject(f"square {index} has the wrong number of columns")
                values.append(value)
            if len(values) != order:
                return reject(f"square {index} has the wrong number of columns")
            if any(not _is_integer(x) for x in values):
                return reject(f"square {index} has a non-integer symbol")
            rows.append([int(x) for x in values])
        if len(rows) != order:
            return reject(f"square {index} has the wrong number of rows")
        alphabet = set(rows[0])
        if len(alphabet) != order or any(set(row) != alphabet for row in rows):
            return reject(f"square {index} has a non-permutation row")
        if any({rows[i][j] for i in range(order)} != alphabet for j in range(order)):
            return reject(f"square {index} has a non-permutation column")
        normalized.append(rows)

    if not normalized:
        return reject("at least one square is required")

    counts = tuple(
        (a, b, len({(normalized[a][i][j], normalized[b][i][j])
                     for i in range(order) for j in range(order)}))
        for a, b in combinations(range(len(normalized)), 2)
    )
    issues = tuple(f"squares {a} and {b} are not orthogonal" for a, b, count in counts if count != order * order)
    coverage = sum(count for _, _, count in counts) / (len(counts) * order * order) if counts else None
    return MOLSVerification(not issues, counts, coverage, issues)
