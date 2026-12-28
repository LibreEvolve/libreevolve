"""Exact bounded verifier for finite, two-color Ramsey constructions."""

from dataclasses import dataclass

MAX_VERTICES = 64


@dataclass(frozen=True)
class Result:
    is_valid: bool
    score: int
    reason: str
    color: int | None = None
    vertices: tuple[int, ...] = ()


def _clique(
    adjacency: list[int], target: int, candidates: int, chosen: tuple[int, ...] = ()
) -> tuple[int, ...] | None:
    if len(chosen) == target:
        return chosen
    while candidates.bit_count() >= target - len(chosen):
        bit = candidates & -candidates
        candidates ^= bit
        vertex = bit.bit_length() - 1
        found = _clique(adjacency, target, candidates & adjacency[vertex], chosen + (vertex,))
        if found is not None:
            return found
    return None


def verify(matrix: object, red_size: int, blue_size: int) -> Result:
    """Check a zero-diagonal symmetric integer matrix; 1 is red, 0 blue.

    Rejections score -1. A forbidden clique includes its color and vertices.
    Invalid input is rejected before clique search.
    """
    if any(
        type(k) is not int or not 2 <= k <= MAX_VERTICES
        for k in (red_size, blue_size)
    ):
        return Result(False, -1, "invalid_target")
    if type(matrix) is not list and type(matrix) is not tuple:
        return Result(False, -1, "invalid_matrix")
    n = len(matrix)
    if not 1 <= n <= MAX_VERTICES:
        return Result(False, -1, "invalid_matrix")
    if any(
        (type(row) is not list and type(row) is not tuple) or len(row) != n
        for row in matrix
    ):
        return Result(False, -1, "invalid_matrix")
    if any(type(cell) is not int or cell not in (0, 1) for row in matrix for cell in row):
        return Result(False, -1, "invalid_matrix")
    if any(matrix[i][i] != 0 for i in range(n)) or any(
        matrix[i][j] != matrix[j][i] for i in range(n) for j in range(i)
    ):
        return Result(False, -1, "invalid_matrix")

    full = (1 << n) - 1
    red = [sum(matrix[i][j] << j for j in range(n)) for i in range(n)]
    blue = [full & ~red[i] & ~(1 << i) for i in range(n)]
    for color, adjacency, target in ((1, red, red_size), (0, blue, blue_size)):
        found = _clique(adjacency, target, full)
        if found is not None:
            return Result(False, -1, "forbidden_clique", color, found)
    return Result(True, n, "valid")
