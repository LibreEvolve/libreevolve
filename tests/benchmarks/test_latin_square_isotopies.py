"""Metamorphic parity checks on small complete Latin squares."""

from collections.abc import Sequence
from math import prod
from pathlib import Path
import sys

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from libreevolve.problems.benchmarks.algebraic_combinatorics.berczy import (  # noqa: E402
    count_square_parities,
    latin_square_signs,
)


def cycle_sign(permutation: Sequence[int]) -> int:
    """Compute a permutation's sign from its disjoint cycle decomposition."""
    seen: set[int] = set()
    cycles = 0
    for start in range(len(permutation)):
        if start not in seen:
            cycles += 1
            current = start
            while current not in seen:
                seen.add(current)
                current = permutation[current]
    return (-1) ** (len(permutation) - cycles)


def oracle_signs(square: Sequence[Sequence[int]]) -> tuple[int, int]:
    """Independent row/column oracle using only cycle decomposition."""
    return (
        prod(cycle_sign(row) for row in square),
        prod(cycle_sign(column) for column in zip(*square)),
    )


def klein_four_square() -> list[list[int]]:
    return [[row ^ column for column in range(4)] for row in range(4)]


def s3_multiplication_square() -> list[list[int]]:
    """Cayley table for S3, with elements encoded as permutations of 0,1,2."""
    elements = [
        (0, 1, 2),
        (1, 0, 2),
        (0, 2, 1),
        (2, 1, 0),
        (1, 2, 0),
        (2, 0, 1),
    ]
    indexes = {element: index for index, element in enumerate(elements)}
    return [
        [indexes[tuple(left[right[i]] for i in range(3))] for right in elements]
        for left in elements
    ]


def transform(
    square: Sequence[Sequence[int]],
    row_order: Sequence[int],
    column_order: Sequence[int],
    symbols: Sequence[int],
    *,
    transpose: bool = False,
) -> list[list[int]]:
    transformed = [
        [symbols[square[row][column]] for column in column_order]
        for row in row_order
    ]
    return [list(row) for row in zip(*transformed)] if transpose else transformed


def square_sign(square: Sequence[Sequence[int]]) -> int:
    rows, columns = oracle_signs(square)
    return rows * columns


@pytest.mark.parametrize("square", [klein_four_square(), s3_multiplication_square()])
def test_group_tables_and_isotopies_match_cycle_oracle(square):
    order = len(square)
    reverse = list(reversed(range(order)))
    rotate = list(range(1, order)) + [0]
    transforms = [
        transform(square, reverse, rotate, reverse),
        transform(square, rotate, reverse, rotate, transpose=True),
        transform(square, reverse, reverse, rotate, transpose=True),
    ]
    for candidate in [square, *transforms]:
        assert latin_square_signs(candidate, order) == oracle_signs(candidate)


def test_odd_order_and_mixed_sign_batch_match_oracle():
    square = [[(row + column) % 3 for column in range(3)] for row in range(3)]
    candidates = [
        square,
        transform(square, [1, 0, 2], [0, 1, 2], [0, 1, 2]),
        transform(square, [0, 1, 2], [1, 0, 2], [0, 1, 2]),
        transform(square, [2, 1, 0], [1, 2, 0], [2, 0, 1], transpose=True),
    ]
    expected = [square_sign(candidate) for candidate in candidates]
    assert set(expected) == {-1, 1}
    assert [latin_square_signs(candidate, 3) for candidate in candidates] == [
        oracle_signs(candidate) for candidate in candidates
    ]
    even = expected.count(1)
    odd = expected.count(-1)
    assert count_square_parities(candidates, 3, len(candidates)) == (even, odd)


@pytest.mark.parametrize("square", [klein_four_square(), s3_multiplication_square()])
def test_repeated_square_entries_are_counted_independently(square):
    order = len(square)
    repeated = [square, square]
    expected = (2, 0) if square_sign(square) == 1 else (0, 2)
    assert count_square_parities(repeated, order, 2) == expected


@pytest.mark.parametrize("invalid_first", [False, True])
def test_batch_rejects_column_corruption_even_when_every_row_is_a_permutation(
    invalid_first,
):
    valid = klein_four_square()
    corrupted = [row.copy() for row in valid]
    corrupted[0][0], corrupted[0][1] = corrupted[0][1], corrupted[0][0]
    assert all(sorted(row) == list(range(4)) for row in corrupted)
    with pytest.raises(ValueError):
        latin_square_signs(corrupted, 4)

    batch = [corrupted, valid] if invalid_first else [valid, corrupted]
    with pytest.raises(ValueError):
        count_square_parities(batch, 4, 2)
