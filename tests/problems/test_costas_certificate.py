"""Exact Costas certificates and input validation."""

from array import array
from ctypes import c_int
from itertools import combinations, permutations

import pytest

from libreevolve.problems.benchmarks.costas import verify_costas


def test_welch_order_six():
    # Powers of 3 modulo 7, shifted to zero-based values.
    result = verify_costas([0, 2, 1, 5, 3, 4], 6)
    assert result.valid is True
    assert result.collision_penalty == 0
    assert result.is_costas is True


@pytest.mark.parametrize("values", [list(range(6)), list(reversed(range(6)))])
def test_identity_and_reverse_count_all_colliding_pairs(values):
    result = verify_costas(values, 6)
    assert result.valid is True
    assert result.collision_penalty == 20  # C(5,2) + C(4,2) + C(3,2) + C(2,2)
    assert result.is_costas is False


def test_multiplicity_three_is_three_pairs():
    result = verify_costas([0, 1, 2, 3], 4)
    assert result.collision_penalty == 4  # C(3,2) + C(2,2)


@pytest.mark.parametrize("values", [
    None, 42, "012", {0: 0, 1: 1, 2: 2}, [0, 1], [0, 1, 2, 3],
    [0, 0, 2], [0, 1, 3], [-1, 1, 2], [False, 1, 2],
    [0.0, 1, 2], [0, 1, None], [[0], 1, 2],
])
def test_invalid_candidate_is_not_scored(values):
    result = verify_costas(values, 3)
    assert result.valid is False
    assert result.collision_penalty is None
    assert result.is_costas is False


@pytest.mark.parametrize(
    ("values", "order"),
    [
        pytest.param(range(10**30), 6, id="oversized-range"),
        pytest.param(
            memoryview(bytes(range(6))).cast("B", shape=(2, 3)), 2, id="two-dimensional"
        ),
        pytest.param(memoryview(array("i", [0, 1])), 3, id="short-integer-view"),
        pytest.param(memoryview(array("i", [0, 0, 2])), 3, id="duplicate-integer-view"),
        pytest.param(memoryview(array("i", [0, 1, 3])), 3, id="out-of-range-integer-view"),
        pytest.param(memoryview(array("d", [0, 1, 2])), 3, id="float-view"),
        pytest.param(memoryview((c_int * 3)(0, 1, 2)), 3, id="unsupported-view-format"),
    ],
)
def test_malformed_sequence_is_not_scored(values, order):
    result = verify_costas(values, order)
    assert result.valid is False
    assert result.collision_penalty is None
    assert result.is_costas is False


def test_flat_integer_view():
    result = verify_costas(memoryview(array("i", [0, 2, 1, 5, 3, 4])), 6)
    assert result.valid is True
    assert result.collision_penalty == 0
    assert result.is_costas is True


def test_verifier_scores_the_values_it_validated():
    class ChangingList(list):
        def __iter__(self):
            yield from super().__iter__()
            self[:] = range(len(self))

    values = ChangingList([0, 2, 1, 5, 3, 4])
    result = verify_costas(values, 6)
    assert result.valid is True
    assert result.collision_penalty == 0
    assert result.is_costas is True


@pytest.mark.parametrize("first", [-1, 3, True, 1.0])
def test_verifier_stops_at_first_invalid_value(first):
    class LazyList(list):
        def __iter__(self):
            yield first
            pytest.fail("the verifier read past an invalid value")

    result = verify_costas(LazyList([first, 0, 2]), 3)
    assert result.valid is False
    assert result.collision_penalty is None
    assert result.is_costas is False


def test_verifier_rejects_an_overlong_iterator_without_draining_it():
    class OverlongList(list):
        def __iter__(self):
            yield from super().__iter__()
            yield 0
            pytest.fail("the verifier read past the first extra value")

    result = verify_costas(OverlongList([0, 2, 1]), 3)
    assert result.valid is False
    assert result.collision_penalty is None
    assert result.is_costas is False


@pytest.mark.parametrize("order", [0, -1, True, 3.0, None, "3"])
def test_invalid_order_is_rejected(order):
    with pytest.raises(ValueError):
        verify_costas([0, 1, 2], order)


def test_singleton():
    result = verify_costas([0], 1)
    assert (result.valid, result.collision_penalty, result.is_costas) == (True, 0, True)


def test_all_small_permutations_against_direct_vector_pairs():
    for n in range(1, 8):
        for permutation in permutations(range(n)):
            vectors = [(j - i, permutation[j] - permutation[i])
                       for i, j in combinations(range(n), 2)]
            expected = sum(a == b for a, b in combinations(vectors, 2))
            result = verify_costas(permutation, n)
            assert result.valid is True
            assert result.collision_penalty == expected
            assert result.is_costas == (expected == 0)
