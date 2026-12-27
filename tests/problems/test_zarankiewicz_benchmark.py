"""Offline checks for the oriented bipartite construction verifier."""
from itertools import combinations, product

import pytest

from libreevolve.problems.benchmarks.zarankiewicz import verify_bipartite_construction


SQUARE_FREE = [
    [1, 1, 1, 0],
    [1, 0, 0, 1],
    [0, 1, 0, 1],
    [0, 0, 1, 1],
]


def test_nine_edges_and_rectangle() -> None:
    result = verify_bipartite_construction(SQUARE_FREE, 4, 4, 2, 2, 9)
    assert result.valid and result.edge_count == 9 and result.status == "valid"
    matrix = [row[:] for row in SQUARE_FREE]
    matrix[1][1] = 1
    result = verify_bipartite_construction(matrix, 4, 4, 2, 2, 10)
    assert not result.valid and result.status == "forbidden_biclique"
    assert result.edge_count == 10


def test_asymmetric_orientation_and_vacuous_cases() -> None:
    matrix = [[1, 1, 1], [1, 1, 1]]
    assert not verify_bipartite_construction(matrix, 2, 3, 2, 3, 6).valid
    assert verify_bipartite_construction(matrix, 2, 3, 3, 2, 6).valid
    transpose = [[1, 1], [1, 1], [1, 1]]
    assert not verify_bipartite_construction(transpose, 3, 2, 3, 2, 6).valid
    assert verify_bipartite_construction(matrix, 2, 3, 1, 4, 6).valid
    assert verify_bipartite_construction([], 0, 3, 1, 1, 0).valid
    assert verify_bipartite_construction([[], []], 2, 0, 1, 1, 0).valid


@pytest.mark.parametrize("matrix,m,n,s,t,count", [
    ([[1], [1, 0]], 2, 2, 2, 2, 2),
    ([[1, 0]], 2, 2, 2, 2, 1),
    ([[1, 0, 0]], 1, 2, 2, 2, 1),
    ([[1, 2]], 1, 2, 1, 1, 1),
    ([[True]], 1, 1, 1, 1, 1),
    ([[1.0]], 1, 1, 1, 1, 1),
    (["10"], 1, 2, 1, 1, 1),
    (None, 1, 1, 1, 1, 0),
    ([[1]], 1, 1, 1, 1, 0),
    ([[1]], 1, 1, 1, 1, True),
    ([[1]], 1, 1, 0, 1, 1),
    ([[1]], 1, 1, 1, -1, 1),
    ([[1]], True, 1, 1, 1, 1),
    ([[1]], 1, -1, 1, 1, 1),
    ([[1]], 1, 1, 1.0, 1, 1),
])
def test_invalid_input(matrix, m, n, s, t, count) -> None:
    result = verify_bipartite_construction(matrix, m, n, s, t, count)
    assert not result.valid and result.status == "invalid_input"
    assert result.diagnostic and len(result.diagnostic) <= 160


def test_exhaustive_tiny_matrices_against_independent_oracle() -> None:
    for m, n in ((1, 3), (2, 3), (3, 2), (3, 3)):
        for entries in product((0, 1), repeat=m * n):
            matrix = [list(entries[i*n:(i+1)*n]) for i in range(m)]
            for s in range(1, m + 2):
                for t in range(1, n + 2):
                    forbidden = any(
                        all(matrix[i][j] for i in left for j in right)
                        for left in combinations(range(m), s)
                        for right in combinations(range(n), t)
                    )
                    result = verify_bipartite_construction(matrix, m, n, s, t, sum(entries))
                    assert result.valid is not forbidden
                    assert result.status == ("forbidden_biclique" if forbidden else "valid")
