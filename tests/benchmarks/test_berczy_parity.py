"""Exact Latin-square parity and validation tests."""

from itertools import permutations
from math import prod

import pytest

from libreevolve.problems.benchmarks.algebraic_combinatorics.berczy import (
    count_square_parities,
    latin_square_signs,
    permutation_sign,
)


def cyclic(order):
    return [[(row + col) % order for col in range(order)] for row in range(order)]


def cycle_sign(permutation):
    # Independent calculation: a cycle of length k contributes (-1)**(k-1).
    seen = set()
    cycles = 0
    for start in range(len(permutation)):
        if start not in seen:
            cycles += 1
            current = start
            while current not in seen:
                seen.add(current)
                current = permutation[current]
    return (-1) ** (len(permutation) - cycles)


@pytest.mark.parametrize("order, expected", [(4, 1), (6, -1)])
def test_cyclic_squares_and_swaps(order, expected):
    square = cyclic(order)
    rows, columns = latin_square_signs(square, order)
    assert rows == prod(cycle_sign(row) for row in square) == expected
    assert columns == prod(cycle_sign(col) for col in zip(*square)) == expected
    row_swap = square.copy()
    row_swap[0], row_swap[1] = row_swap[1], row_swap[0]
    col_swap = [row.copy() for row in square]
    for row in col_swap:
        row[0], row[1] = row[1], row[0]
    assert latin_square_signs(row_swap, order) == (rows, columns)
    assert latin_square_signs(col_swap, order) == (rows, columns)
    assert count_square_parities([square, row_swap, col_swap], order, 3) == (3, 0)


def test_odd_order_swaps_flip_square_sign():
    square = cyclic(3)
    row_swap = [square[1], square[0], square[2]]
    col_swap = [[row[1], row[0], row[2]] for row in square]
    rows, columns = latin_square_signs(square, 3)
    assert latin_square_signs(row_swap, 3) == (rows, -columns)
    assert latin_square_signs(col_swap, 3) == (-rows, columns)
    assert count_square_parities([square, row_swap, col_swap], 3, 3) == (1, 2)


def test_permutation_sign_matches_independent_cycles():
    for permutation in permutations(range(6)):
        assert permutation_sign(permutation) == cycle_sign(permutation)


@pytest.mark.parametrize("square,order", [
    ([[0, 1], [0, 1]], 2),  # repeated columns
    ([[0, 0], [1, 1]], 2),  # repeated rows
    ([[0, 1], [1]], 2),  # ragged
    ([[0, 1]], 2),  # incomplete
    ([[0, 2], [2, 0]], 2),  # out of range
    ([[0, -1], [-1, 0]], 2),
    ([[False, 1], [1, 0]], 2),
    ([], 0),
])
def test_invalid_square_rejected(square, order):
    with pytest.raises(ValueError):
        latin_square_signs(square, order)


@pytest.mark.parametrize("permutation", [[0, 0], [1, 2], [-1, 0], [False, 1]])
def test_invalid_permutation_rejected(permutation):
    with pytest.raises(ValueError):
        permutation_sign(permutation)


def test_collection_bounds_and_atomic_failure():
    square = cyclic(4)
    assert count_square_parities([], 4, 0) == (0, 0)
    with pytest.raises(ValueError):
        count_square_parities([square, square], 4, 1)
    with pytest.raises(ValueError):
        count_square_parities([square, square[:-1]], 4, 2)
    with pytest.raises(ValueError):
        count_square_parities([], 0, 0)
    with pytest.raises(ValueError):
        count_square_parities([], 4, -1)
