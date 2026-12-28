"""Offline checks for exact Hadamard verification."""

import numpy as np
import pytest

from libreevolve.problems.benchmarks.hadamard import MAX_ORDER, verify_hadamard


def sylvester(n):
    matrix = [[1]]
    while len(matrix) < n:
        matrix = [row + row for row in matrix] + [
            row + [-entry for entry in row] for row in matrix
        ]
    return matrix


def paley_12():
    # Paley construction over F_11, with a bordering row and column.
    residues = {1, 3, 4, 5, 9}
    return [[1] * 12] + [
        [1] + [-1 if i == j or (j - i) % 11 in residues else 1 for j in range(11)]
        for i in range(11)
    ]


@pytest.mark.parametrize("matrix", [sylvester(4), sylvester(8), paley_12()])
def test_known_hadamards(matrix):
    result = verify_hadamard(matrix, len(matrix))
    assert result.valid and result.orthogonal
    assert result.penalty == 0
    assert result.hadamard


def test_skew_is_a_separate_condition():
    matrix = paley_12()
    result = verify_hadamard(matrix, 12)
    # Negate all but the first row to obtain the skew convention.
    skew = [matrix[0][:]] + [[-x for x in row] for row in matrix[1:]]
    assert result.hadamard and not result.skew
    result = verify_hadamard(skew, 12)
    assert result.hadamard and result.skew and result.skew_hadamard
    skew[0][1] *= -1
    result = verify_hadamard(skew, 12)
    assert result.valid and not result.orthogonal and not result.skew
    assert not result.skew_hadamard


def test_single_flip_penalty_counts_both_triangles():
    matrix = sylvester(4)
    matrix[0][0] *= -1
    result = verify_hadamard(matrix, 4)
    # Three affected row pairs each have inner product magnitude 2.
    assert result.valid and not result.orthogonal and not result.hadamard
    assert result.penalty == 12


@pytest.mark.parametrize("matrix,order", [
    ([[1, 1], [1]], 2), ([[1]], 2), ([[1, 1], [1, -1]], 1),
    ([[1, 1], [1, 0]], 2), ([[1, 1], [1, True]], 2),
    ([[1, 1], [1, -1.0]], 2), ([], 0), ([[1]], True),
    ([[1]], MAX_ORDER + 1), (None, 1), ([None], 1),
])
def test_invalid_inputs_are_not_certified(matrix, order):
    result = verify_hadamard(matrix, order)
    assert not result.valid
    assert result.penalty is None
    assert not result.orthogonal and not result.hadamard
    assert not result.skew and not result.skew_hadamard


def test_skew_condition_does_not_imply_orthogonality():
    matrix = [[1, 1, 1], [-1, 1, 1], [-1, -1, 1]]
    result = verify_hadamard(matrix, 3)
    assert result.valid and result.skew and not result.orthogonal
    assert not result.skew_hadamard


def test_order_one_and_nonpositive_order():
    result = verify_hadamard([[1]], 1)
    assert result.valid and result.hadamard and result.skew_hadamard
    result = verify_hadamard([[-1]], 1)
    assert result.hadamard and not result.skew
    assert not verify_hadamard([[1]], -1).valid
    assert not verify_hadamard([[1]], 1.0).valid


@pytest.mark.parametrize("unit", ["ns", "D"])
def test_numpy_durations_are_invalid(unit):
    result = verify_hadamard([[np.timedelta64(1, unit)]], 1)
    assert not result.valid and result.penalty is None
    assert not result.orthogonal and not result.skew


@pytest.mark.parametrize("entry", [
    np.int64(-1), np.int64(1), np.uint64(1), np.longlong(-1), np.ulonglong(1),
])
def test_numpy_integer_signs_are_valid(entry):
    result = verify_hadamard(((entry,),), 1)
    assert result.valid and result.hadamard and result.penalty == 0
    assert result.skew == (entry == 1)


@pytest.mark.parametrize("scalar", [np.int64, np.uint64])
def test_numpy_subclass_cannot_turn_zero_into_a_sign(scalar):
    class Sign(scalar):
        def __index__(self):
            return 1

    result = verify_hadamard([[Sign(0)]], 1)
    assert not result.valid and result.penalty is None
    assert not result.hadamard and not result.skew


def test_reported_class_cannot_turn_an_object_into_an_integer():
    class PretendInt:
        @property
        def __class__(self):
            return int

        def __index__(self):
            return 1

    result = verify_hadamard([[PretendInt()]], 1)
    assert not result.valid and result.penalty is None


@pytest.mark.parametrize("container", [list, tuple])
@pytest.mark.parametrize("outer", [True, False])
def test_container_subclasses_cannot_hide_extra_entries(container, outer):
    class EqualToContainer(type):
        def __eq__(cls, other):
            return other is container

    class MisleadingLength(container, metaclass=EqualToContainer):
        def __len__(self):
            return 1

    matrix = MisleadingLength([[1], [1]]) if outer else [MisleadingLength([1, 1])]
    result = verify_hadamard(matrix, 1)
    assert not result.valid and result.penalty is None


def test_int_subclass_is_scored_using_its_actual_integer_value():
    class MisleadingInt(int):
        def __int__(self):
            return -1

    result = verify_hadamard([[1, 1], [1, MisleadingInt(1)]], 2)
    assert result.valid and not result.hadamard
    assert result.penalty == 4
