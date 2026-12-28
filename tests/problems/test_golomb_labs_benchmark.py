from fractions import Fraction
from itertools import product

import pytest

from libreevolve.problems.benchmarks.golomb_labs import (
    verify_golomb_ruler,
    verify_labs_sequence,
)


@pytest.mark.parametrize("marks,length", [([0, 1, 4, 6], 6), ([0, 1, 4, 9, 11], 11)])
def test_golomb_witnesses(marks, length):
    result = verify_golomb_ruler(marks, len(marks))
    assert result.length == length
    assert result.objective == -length


@pytest.mark.parametrize(
    "marks,order",
    [([], 0), ([0], 1), ([0, 1], 3), ([0, 1], True), ([0, 1], 2.0),
     ([1, 2], 2), ([-1, 0], 2), ([0, 0], 2), ([0, 2, 1], 3),
     ([0, 1, 2], 3), ([0, 1, 4, 5], 4), ([0, True], 2),
     ([0, 1.0], 2), ([0, '1'], 2)],
)
def test_golomb_rejects_invalid_input(marks, order):
    with pytest.raises(ValueError):
        verify_golomb_ruler(marks, order)


def test_barker_13():
    result = verify_labs_sequence([1, 1, 1, 1, 1, -1, -1, 1, 1, -1, 1, -1, 1])
    assert result.energy == 6
    assert result.merit_factor == Fraction(169, 12)


def test_short_sequences_against_direct_sums():
    for n in range(2, 9):
        for seq in product((-1, 1), repeat=n):
            correlations = tuple(sum(a * b for a, b in zip(seq, seq[k:])) for k in range(1, n))
            energy = sum(c * c for c in correlations)
            result = verify_labs_sequence(seq)
            assert result.correlations == correlations
            assert result.energy == energy
            assert result.merit_factor == Fraction(n * n, 2 * energy)


@pytest.mark.parametrize("seq", [[], [1], [0, 1], [True, -1], [1.0, -1], ['1', -1], [1, 2]])
def test_labs_rejects_invalid_input(seq):
    with pytest.raises(ValueError):
        verify_labs_sequence(seq)
