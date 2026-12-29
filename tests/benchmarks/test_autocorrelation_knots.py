from fractions import Fraction as F

import pytest
import numpy as np

from libreevolve.problems.benchmarks.autocorrelation.knots import (
    MAX_INTERVALS,
    compare_signed_c3,
    self_convolution,
)


def test_uniform_triangle():
    result = self_convolution([2])
    assert result.knots == ((F(-1, 2), F(0)), (F(0), F(2)), (F(1, 2), F(0)))
    assert (result.minimum, result.maximum, result.sup_abs) == (0, 2, 2)
    assert result.integral_abs == 1
    assert result.integral_square == F(4, 3)


def test_unequal_steps():
    result = self_convolution([1, 3])
    assert [y for _, y in result.knots] == [0, F(1, 4), F(3, 2), F(9, 4), 0]
    assert result.integral_abs == 1
    assert result.integral_square == F(37, 24)


def test_signed_crossings():
    result = self_convolution([5, -1], allow_negative=True)
    assert [y for _, y in result.knots] == [0, F(25, 4), F(-5, 2), F(1, 4), 0]
    assert (result.minimum, result.maximum, result.sup_abs) == (F(-5, 2), F(25, 4), F(25, 4))
    assert result.integral_abs == F(1) + F(5, 28) + F(25, 44)
    assert result.integral_square == F(149, 24)


def test_numpy_integer_heights_use_exact_arithmetic():
    heights = [2**32, 4 - 2**32]
    expected = self_convolution(heights, allow_negative=True)
    assert self_convolution([np.int64(h) for h in heights], allow_negative=True) == expected


def test_subdivision_preserves_results():
    coarse = self_convolution([5, -1], allow_negative=True)
    fine = self_convolution([5, 5, -1, -1], allow_negative=True)
    assert (coarse.minimum, coarse.maximum, coarse.sup_abs, coarse.integral_abs, coarse.integral_square) == (
        fine.minimum, fine.maximum, fine.sup_abs, fine.integral_abs, fine.integral_square
    )
    assert fine.knots[::2] == coarse.knots


@pytest.mark.parametrize('heights', [[], [1], [3, -1], [2.0], [True], ['2'], [None], [2] * (MAX_INTERVALS + 1)])
def test_invalid_heights(heights):
    with pytest.raises((TypeError, ValueError)):
        self_convolution(heights)


def test_sign_policy_and_exact_fractions():
    with pytest.raises(ValueError):
        self_convolution([5, -1])
    assert self_convolution([F(1, 2), F(7, 2)]).integral_abs == 1
    with pytest.raises(TypeError):
        self_convolution([2], allow_negative=1)


def test_signed_c3_conventions_separate_on_negative_peak():
    result = compare_signed_c3([5, -4])
    assert (result.earlier, result.earlier_indices) == (F(100), (0,))
    assert (result.corrected, result.corrected_indices) == (F(160), (1,))


def test_signed_c3_conventions_agree_and_reject_zero_sum():
    result = compare_signed_c3([3, -1])
    assert (result.earlier, result.earlier_indices) == (F(9), (0,))
    assert (result.corrected, result.corrected_indices) == (F(9), (0,))
    with pytest.raises(ValueError, match="nonzero sum|undefined"):
        compare_signed_c3([1, -1])


def test_signed_c3_preserves_tied_sample_order():
    result = compare_signed_c3([1, 1, -1])
    assert (result.earlier, result.earlier_indices) == (F(12), (1,))
    assert (result.corrected, result.corrected_indices) == (F(12), (1, 3))


def test_signed_c3_normalizes_rational_heights_with_negative_sum():
    result = compare_signed_c3((-1, -1, F(-1, 2)))
    assert isinstance(result.earlier, F)
    assert isinstance(result.corrected, F)
    assert (result.earlier, result.earlier_indices) == (F(48, 25), (1, 2))
    assert (result.corrected, result.corrected_indices) == (F(48, 25), (1, 2))


@pytest.mark.parametrize("heights", [[2.0], [True], ["2"], [None], {2}])
def test_signed_c3_rejects_nonrational_heights_and_nonsequences(heights):
    with pytest.raises(TypeError):
        compare_signed_c3(heights)


@pytest.mark.parametrize("heights", [[], [2] * (MAX_INTERVALS + 1)])
def test_signed_c3_rejects_invalid_interval_counts(heights):
    with pytest.raises(ValueError, match="intervals"):
        compare_signed_c3(heights)
