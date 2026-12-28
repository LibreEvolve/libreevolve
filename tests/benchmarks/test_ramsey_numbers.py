"""Offline checks for exact two-color Ramsey witnesses."""

from itertools import combinations

import pytest

from libreevolve.problems.benchmarks.ramsey_numbers.initial_programs.seed import solve
from libreevolve.problems.benchmarks.ramsey_numbers.validate import MAX_VERTICES, verify


def graph(n, distances):
    return [[int(i != j and (i - j) % n in distances) for j in range(n)] for i in range(n)]


def assert_violation(matrix, result, red, blue):
    assert not result.is_valid and result.score == -1
    assert result.color in (0, 1)
    vertices = result.vertices
    assert len(vertices) == (red if result.color == 1 else blue)
    assert len(set(vertices)) == len(vertices)
    assert all(0 <= v < len(matrix) for v in vertices)
    assert all(matrix[i][j] == result.color for i, j in combinations(vertices, 2))


def test_known_constructions_and_extensions():
    five = graph(5, {1, 4})
    eight = graph(8, {1, 4, 7})
    assert solve() == five
    for matrix, red, blue in [(five, 3, 3), (eight, 3, 4)]:
        result = verify(matrix, red, blue)
        assert result.is_valid and result.score == len(matrix)
        assert result.vertices == () and result.color is None
        extended = [row + [0] for row in matrix] + [[0] * (len(matrix) + 1)]
        assert_violation(extended, verify(extended, red, blue), red, blue)


@pytest.mark.parametrize("matrix", [None, [], [[0, 1]], [[0, 1], [0, 0]],
    [[1]], [[False]], [[0, 2], [2, 0]], [[0, 1.0], [1.0, 0]],
    [[0, True], [True, 0]], "bad", [[0] * (MAX_VERTICES + 1)] * (MAX_VERTICES + 1)])
def test_malformed_matrix_rejected(matrix):
    result = verify(matrix, 3, 3)
    assert not result.is_valid and result.score == -1
    assert result.vertices == () and result.color is None


@pytest.mark.parametrize("container", [list, tuple])
@pytest.mark.parametrize("outer", [True, False])
def test_container_subclasses_cannot_hide_invalid_cells(container, outer):
    class MisleadingType(type):
        def __eq__(cls, other):
            return other is container

    class HiddenItems(container, metaclass=MisleadingType):
        def __iter__(self):
            return iter(())

    matrix = [[0, 2], [2, 0]]
    if outer:
        matrix = HiddenItems(matrix)
    else:
        matrix = [HiddenItems(row) for row in matrix]
    result = verify(matrix, 3, 3)
    assert not result.is_valid and result.score == -1
    assert result.reason == "invalid_matrix"


@pytest.mark.parametrize("container", [list, tuple])
def test_builtin_list_and_tuple_matrices_are_accepted(container):
    matrix = container(container(row) for row in [[0, 1], [1, 0]])
    assert verify(matrix, 3, 3).is_valid


@pytest.mark.parametrize("red,blue", [(1, 3), (3, 1), (True, 3), (3, 2.0), (65, 3)])
def test_invalid_parameters(red, blue):
    result = verify([[0]], red, blue)
    assert not result.is_valid and result.score == -1


def test_all_tiny_graphs_against_exhaustive_subsets():
    for n in range(1, 6):
        pairs = list(combinations(range(n), 2))
        for bits in range(1 << len(pairs)):
            matrix = [[0] * n for _ in range(n)]
            for k, (i, j) in enumerate(pairs):
                matrix[i][j] = matrix[j][i] = (bits >> k) & 1
            for red, blue in [(2, 3), (3, 2), (3, 3), (3, 4), (4, 3)]:
                forbidden = any(
                    all(matrix[i][j] == color for i, j in combinations(vertices, 2))
                    for color, size in [(1, red), (0, blue)]
                    for vertices in combinations(range(n), size)
                )
                result = verify(matrix, red, blue)
                assert result.is_valid == (not forbidden)
                if forbidden:
                    assert_violation(matrix, result, red, blue)
                else:
                    assert result.score == n


def test_mask_boundary_and_oversized_target():
    matrix = [[0] * MAX_VERTICES for _ in range(MAX_VERTICES)]
    result = verify(matrix, 2, MAX_VERTICES)
    assert_violation(matrix, result, 2, MAX_VERTICES)
    assert result.vertices == tuple(range(MAX_VERTICES))
    assert verify([[0]], 2, MAX_VERTICES).is_valid
