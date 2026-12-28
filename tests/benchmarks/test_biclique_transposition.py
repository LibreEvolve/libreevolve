"""Rectangular, oriented biclique checks against a column-subset oracle."""
from itertools import combinations
from random import Random

import pytest

from libreevolve.problems.benchmarks.zarankiewicz import verify_bipartite_construction


def column_oracle(matrix: list[list[int]], s: int, t: int) -> bool:
    """Whether t columns have at least s common neighboring rows."""
    return any(
        sum(all(row[j] == 1 for j in columns) for row in matrix) >= s
        for columns in combinations(range(len(matrix[0])), t)
    )


def planted(m: int, n: int, s: int, t: int, missing: bool) -> list[list[int]]:
    matrix = [[int(i < s and j < t) for j in range(n)] for i in range(m)]
    if missing:
        matrix[s - 1][t - 1] = 0
    # Extra edges outside the rectangle, leaving the last row and column isolated.
    matrix[0][t] = 1
    matrix[s][0] = 1
    return matrix


def permutations(size: int) -> list[list[int]]:
    return [list(range(size)), list(reversed(range(size))), list(range(1, size)) + [0]]


def transformed(matrix: list[list[int]]):
    m, n = len(matrix), len(matrix[0])
    for rows in permutations(m):
        for columns in permutations(n):
            permuted = [[matrix[i][j] for j in columns] for i in rows]
            yield permuted, False
            yield [list(row) for row in zip(*permuted)], True


def assert_equivalent(matrix: list[list[int]], s: int, t: int, expected: bool) -> None:
    count = sum(map(sum, matrix))
    assert column_oracle(matrix, s, t) is (not expected)
    for candidate, transposed in transformed(matrix):
        left, right = (t, s) if transposed else (s, t)
        assert column_oracle(candidate, left, right) is (not expected)
        result = verify_bipartite_construction(
            candidate, len(candidate), len(candidate[0]), left, right, count
        )
        assert (result.valid, result.status, result.edge_count) == (
            expected, "valid" if expected else "forbidden_biclique", count
        )


@pytest.mark.parametrize("m,n,s,t", [(5, 7, 2, 3), (7, 5, 3, 2), (6, 8, 3, 4)])
@pytest.mark.parametrize("missing", [False, True])
def test_planted_rectangles_and_missing_corners(m, n, s, t, missing) -> None:
    matrix = planted(m, n, s, t, missing)
    assert not any(matrix[-1])
    assert all(row[-1] == 0 for row in matrix)
    assert_equivalent(matrix, s, t, expected=missing)


def test_bounded_rectangles_against_column_oracle() -> None:
    rng = Random(821)
    for m, n in ((5, 7), (7, 5), (6, 8)):
        for threshold in (2, 5, 8):
            for _ in range(4):
                matrix = [[int(rng.randrange(10) < threshold) for _ in range(n)] for _ in range(m)]
                for s, t in ((2, 3), (3, 2), (3, 4), (m + 1, 2), (2, n + 1)):
                    assert_equivalent(matrix, s, t, expected=not column_oracle(matrix, s, t))


def test_transpose_requires_swapping_forbidden_sizes() -> None:
    matrix = planted(5, 7, 2, 3, False)
    transpose = [list(row) for row in zip(*matrix)]
    count = sum(map(sum, matrix))
    original = verify_bipartite_construction(matrix, 5, 7, 2, 3, count)
    swapped = verify_bipartite_construction(transpose, 7, 5, 3, 2, count)
    unswapped = verify_bipartite_construction(transpose, 7, 5, 2, 3, count)
    assert (original.valid, original.status, original.edge_count) == (False, "forbidden_biclique", count)
    assert (swapped.valid, swapped.status, swapped.edge_count) == (False, "forbidden_biclique", count)
    assert (unswapped.valid, unswapped.status, unswapped.edge_count) == (True, "valid", count)
    assert not column_oracle(transpose, 2, 3)


@pytest.mark.parametrize("missing", [False, True])
def test_wrong_count_stays_input_error_after_transformations(missing: bool) -> None:
    matrix = planted(5, 7, 2, 3, missing)
    count = sum(map(sum, matrix))
    for candidate, transposed in transformed(matrix):
        s, t = (3, 2) if transposed else (2, 3)
        result = verify_bipartite_construction(
            candidate, len(candidate), len(candidate[0]), s, t, count + 1
        )
        assert (result.valid, result.status, result.edge_count) == (False, "invalid_input", count)
