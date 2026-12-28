"""Exact parity of supplied Latin squares; no squares are enumerated here.

The alphabet of an order-n square is the ordered set 0, ..., n-1.
A row or column is viewed as a permutation in position order, with sign
(-1) to its inversion count. The square's sign is the product of all row
and column signs. A positive sign is even and a negative sign is odd.
"""

from collections.abc import Sequence
from math import prod


def _order(order: int) -> None:
    if type(order) is not int or order <= 0:
        raise ValueError("order must be a positive integer")


def permutation_sign(permutation: Sequence[int]) -> int:
    """Return +1 or -1 for a permutation of 0 through len(permutation)-1."""
    if not isinstance(permutation, Sequence) or isinstance(permutation, (str, bytes)):
        raise ValueError("permutation must be a sequence")
    n = len(permutation)
    if any(type(value) is not int for value in permutation) or set(permutation) != set(range(n)):
        raise ValueError("entries must be a permutation of 0 through n-1")
    inversions = sum(
        permutation[i] > permutation[j]
        for i in range(n)
        for j in range(i + 1, n)
    )
    return -1 if inversions % 2 else 1


def latin_square_signs(square: Sequence[Sequence[int]], order: int) -> tuple[int, int]:
    """Validate a complete square and return (row sign product, column sign product).

    Raises ValueError for invalid order, dimensions, symbols, rows or columns.
    """
    _order(order)
    if not isinstance(square, Sequence) or isinstance(square, (str, bytes)) or len(square) != order:
        raise ValueError("square must have exactly order rows")
    for row in square:
        if not isinstance(row, Sequence) or isinstance(row, (str, bytes)) or len(row) != order:
            raise ValueError("each row must have exactly order entries")
    row_product = prod(permutation_sign(row) for row in square)
    column_product = prod(permutation_sign(column) for column in zip(*square))
    return row_product, column_product


def count_square_parities(
    squares: Sequence[Sequence[Sequence[int]]], order: int, max_squares: int
) -> tuple[int, int]:
    """Return (even, odd) counts for a bounded, fully validated collection.

    The caller supplies a finite sequence and a nonnegative maximum size.
    Invalid or incomplete input raises ValueError without returning counts.
    Repeated squares are counted as separate supplied entries.
    """
    _order(order)
    if type(max_squares) is not int or max_squares < 0:
        raise ValueError("max_squares must be a nonnegative integer")
    if not isinstance(squares, Sequence) or isinstance(squares, (str, bytes)):
        raise ValueError("squares must be a finite sequence")
    if len(squares) > max_squares:
        raise ValueError("collection exceeds max_squares")
    even = odd = 0
    for square in squares:
        rows, columns = latin_square_signs(square, order)
        if rows * columns == 1:
            even += 1
        else:
            odd += 1
    return even, odd
