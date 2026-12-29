"""Self-contained integer scoring for the scaffolded Latin square task."""

from __future__ import annotations

from itertools import combinations
from math import comb
from typing import TypedDict


CASES = ((4, 3), (5, 4), (7, 6), (10, 2))


class Score(TypedDict):
    is_valid: bool
    pair_coverage: float
    exact_mols: int
    outputs: dict[str, object]


def _invalid(reason: str) -> Score:
    return {
        "is_valid": False,
        "pair_coverage": 0.0,
        "exact_mols": 0,
        "outputs": {"reason": reason},
    }


def _count_pairs(squares: object, n: int, k: int) -> int | None:
    """Count distinct superpositions per square pair, rejecting non-Latin input."""
    if type(squares) is not list or len(squares) != k:
        return None
    alphabet = set(range(n))
    for square in squares:
        if type(square) is not list or len(square) != n:
            return None
        for row in square:
            if type(row) is not list or len(row) != n:
                return None
            if any(type(x) is not int for x in row) or set(row) != alphabet:
                return None
        if any(set(column) != alphabet for column in zip(*square)):
            return None
    return sum(
        len({(a[i][j], b[i][j]) for i in range(n) for j in range(n)})
        for a, b in combinations(squares, 2)
    )


def evaluate(code: str) -> Score:
    namespace: dict[str, object] = {"__name__": "_libreevolve_candidate"}
    try:
        exec(compile(code, "<candidate>", "exec"), namespace)
    except Exception as error:
        return _invalid(f"candidate_load_failed:{type(error).__name__}")
    solve = namespace.get("solve")
    if not callable(solve):
        return _invalid("missing_solve")

    coverage: dict[str, float] = {}
    exact = True
    for n, k in CASES:
        try:
            squares = solve(n, k)
        except Exception as error:
            return _invalid(f"order {n}: candidate_raised:{type(error).__name__}")
        # Score immediately so later calls cannot rewrite earlier witnesses.
        count = _count_pairs(squares, n, k)
        if count is None:
            return _invalid(f"order {n}: expected {k} Latin squares on 0..{n - 1}")
        maximum = comb(k, 2) * n * n
        coverage[str(n)] = count / maximum
        exact = exact and count == maximum
    return {
        "is_valid": True,
        "pair_coverage": sum(coverage.values()) / len(CASES),
        "exact_mols": int(exact),
        "outputs": {"coverage_by_order": coverage},
    }
