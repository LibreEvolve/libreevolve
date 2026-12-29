"""Score public Zarankiewicz constructions by independently verified edge count."""

from __future__ import annotations

from itertools import combinations
from typing import TypedDict

# (left vertices, right vertices) for the public K_{2,2}-free cases.
CASES = ((4, 4), (7, 7))


class Diagnostics(TypedDict):
    reason: str | None
    case: int | None


class Evaluation(TypedDict):
    is_valid: bool
    edge_count: int
    outputs: Diagnostics


def _invalid(reason: str, case: int | None = None) -> Evaluation:
    return {"is_valid": False, "edge_count": 0, "outputs": {"reason": reason, "case": case}}


def evaluate(code: str) -> Evaluation:
    """Require a plain binary matrix per case; no claimed scores are accepted."""
    namespace: dict[str, object] = {"__name__": "_libreevolve_candidate"}
    try:
        exec(compile(code, "<candidate>", "exec"), namespace)  # noqa: S102
    except BaseException:
        return _invalid("candidate_load_failed")
    solve = namespace.get("solve")
    if not callable(solve):
        return _invalid("missing_solve")

    total = 0
    for index, (m, n) in enumerate(CASES):
        try:
            matrix = solve(m, n, 2, 2)
        except BaseException:
            return _invalid("candidate_raised", index)
        if type(matrix) is not list or len(matrix) != m or any(
            type(row) is not list or len(row) != n for row in matrix
        ):
            return _invalid("invalid_matrix_shape", index)

        # Keep the scaffolded checker self-contained. For K_{2,2}, a pair of
        # right vertices may appear together in at most one row.
        seen: set[tuple[int, int]] = set()
        for row in matrix:
            neighbors: list[int] = []
            for column, cell in enumerate(row):
                if type(cell) is not int or cell not in (0, 1):
                    return _invalid("invalid_matrix_entry", index)
                if cell == 1:
                    neighbors.append(column)
            for pair in combinations(neighbors, 2):
                if pair in seen:
                    return _invalid("forbidden_biclique", index)
                seen.add(pair)
            total += len(neighbors)

    return {"is_valid": True, "edge_count": total, "outputs": {"reason": None, "case": None}}
