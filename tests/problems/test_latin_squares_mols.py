from itertools import permutations

import numpy as np
import pytest

from libreevolve.problems.benchmarks.combinatorial_designs import verify_mols


def affine_five():
    return [
        [[(row + slope * column) % 5 for column in range(5)] for row in range(5)]
        for slope in range(1, 5)
    ]


def order_four():
    # Addition and multiplication in GF(4), represented by two-bit integers.
    def multiply(a, b):
        result = 0
        for _ in range(2):
            if b & 1:
                result ^= a
            b >>= 1
            a <<= 1
            if a & 4:
                a ^= 7
        return result

    return [
        [[row ^ multiply(slope, column) for column in range(4)] for row in range(4)]
        for slope in range(1, 4)
    ]


@pytest.mark.parametrize('squares, order, pair_count', [(affine_five(), 5, 6), (order_four(), 4, 3)])
def test_known_complete_sets(squares, order, pair_count):
    result = verify_mols(squares, order)
    assert result.valid
    assert result.pair_coverage == 1
    assert len(result.pair_counts) == pair_count
    assert all(count == order * order for _, _, count in result.pair_counts)
    assert result.issues == ()


def test_one_based_square_and_complete_set_are_valid():
    assert verify_mols([[[1, 2], [2, 1]]], 2).valid
    squares = [[[value + 1 for value in row] for row in square] for square in order_four()]
    result = verify_mols(squares, 4)
    assert result.valid
    assert result.pair_coverage == 1
    assert all(count == 16 for _, _, count in result.pair_counts)


def test_independent_integer_alphabets_preserve_orthogonality():
    alphabets = [(-10, 7, 100, 200), (50, -4, 9, 0), (8, 20, -30, 400)]
    squares = [
        [[alphabet[value] for value in row] for row in square]
        for square, alphabet in zip(order_four(), alphabets)
    ]
    result = verify_mols(squares, 4)
    assert result.valid
    assert result.pair_counts == ((0, 1, 16), (0, 2, 16), (1, 2, 16))
    assert result.pair_coverage == 1


def test_distinct_rows_must_use_the_same_alphabet():
    result = verify_mols([[[1, 2], [3, 4]]], 2)
    assert not result.valid
    assert result.pair_counts == ()
    assert result.pair_coverage is None


def test_one_bad_pair_invalidates_all_and_score_is_order_independent():
    a, b, c, _ = affine_five()
    squares = [a, b, c, a]
    for ordering in permutations(squares):
        result = verify_mols(ordering, 5)
        assert not result.valid
        assert result.pair_coverage == pytest.approx(130 / 150)
        assert sorted(count for _, _, count in result.pair_counts) == [5, 25, 25, 25, 25, 25]


def test_duplicate_pair():
    a = affine_five()[0]
    result = verify_mols([a, a], 5)
    assert not result.valid
    assert result.pair_counts == ((0, 1, 5),)
    assert result.pair_coverage == pytest.approx(0.2)


def test_single_latin_square_is_vacuously_valid_without_pair_score():
    result = verify_mols([affine_five()[0]], 5)
    assert result.valid
    assert result.pair_counts == ()
    assert result.pair_coverage is None


def test_numpy_integer_arrays_are_supported():
    assert verify_mols(np.array(order_four(), dtype=np.int64), np.int64(4)).valid
    assert verify_mols(np.array([[[0]]], dtype=np.uint64), np.uint64(1)).valid


@pytest.mark.parametrize('squares', [range(10**30), [range(10**30)], [[range(10**30)]]])
def test_oversized_inputs_are_rejected_without_materializing(squares):
    result = verify_mols(squares, 1)
    assert not result.valid
    assert result.issues
    assert result.pair_counts == ()
    assert result.pair_coverage is None


def test_extra_rows_and_symbols_are_not_consumed_beyond_the_first_extra():
    def bounded(items):
        yield from items
        raise AssertionError('consumed beyond the first extra item')

    for squares in ([bounded([[0], [0]])], [[bounded([0, 1])]]):
        result = verify_mols(squares, 1)
        assert not result.valid
        assert result.issues
        assert result.pair_counts == ()
        assert result.pair_coverage is None


def test_valid_single_pass_iterators():
    squares = (iter(map(iter, square)) for square in order_four())
    result = verify_mols(squares, 4)
    assert result.valid
    assert result.pair_coverage == 1


@pytest.mark.parametrize('squares, order', [
    ({((0, 1), (1, 0)): 'ignored'}, 2),
    ({((0, 1), (1, 0))}, 2),
    (frozenset({((0, 1), (1, 0))}), 2),
    ([{(0, 1): 'ignored', (1, 0): 'ignored'}], 2),
    ([{(0, 1), (1, 0)}], 2),
    ([frozenset({(0, 1), (1, 0)})], 2),
    ([[{0: 9, 1: 9}, {1: 9, 0: 9}]], 2),
    ([[{0}]], 1),
    ([[frozenset({0})]], 1),
])
def test_unordered_containers_are_rejected_at_every_level(squares, order):
    result = verify_mols(squares, order)
    assert not result.valid
    assert result.issues
    assert result.pair_counts == ()
    assert result.pair_coverage is None


@pytest.mark.parametrize('squares, order', [
    ([[[np.timedelta64(0, 'D')]]], 1),
    ([[[np.timedelta64(0, 'ns')]]], 1),
    ([[[0]]], np.timedelta64(1, 'D')),
    ([[[0]]], np.timedelta64(1, 'ns')),
])
def test_numpy_durations_are_not_integers(squares, order):
    result = verify_mols(squares, order)
    assert not result.valid
    assert result.issues
    assert result.pair_counts == ()
    assert result.pair_coverage is None


@pytest.mark.parametrize('squares, order', [
    ([], 5),
    ([affine_five()[0][:-1]], 5),
    ([[[0, 1], [1]]], 2),
    ([[[0, 1], [0, 1]]], 2),  # Rows are permutations; columns are not.
    ([[[0, 2], [1, 0]]], 2),
    ([[[0, -1], [1, 0]]], 2),
    ([[[0, True], [1, 0]]], 2),
    ([[[0, 1.0], [1, 0]]], 2),
    ([[[0, '1'], [1, 0]]], 2),
    pytest.param([[[0]]], 10**4300, id="order-exceeds-decimal-digit-limit"),
    ([[[0]]], 0),
    ([[[0]]], True),
    ([[[0]]], 1.0),
    (None, 2),
    ([None], 2),
])
def test_malformed_or_non_latin_inputs_do_not_receive_coverage(squares, order):
    result = verify_mols(squares, order)
    assert not result.valid
    assert result.issues
    assert result.pair_coverage is None
    assert result.pair_counts == ()
