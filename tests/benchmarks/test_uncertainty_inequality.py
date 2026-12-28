from fractions import Fraction

import pytest

from libreevolve.problems.benchmarks.uncertainty_inequality import (
    _nonnegative_tail,
    verify_witness,
)


def test_analytic_witness_and_exact_bound():
    # H_4(r)-12 = 16 r^2 (r^2-3).
    result = verify_witness({0: -12, 4: 1}, 3)
    assert result.polynomial == (0, -48, 16)
    assert result.radius_squared == 3
    assert result.bound_over_pi == Fraction(3, 2)
    assert verify_witness({0: -12, 4: 1}, 4).bound_over_pi == 2
    scaled = verify_witness({0: -6, 4: Fraction(1, 2)}, Fraction(7, 2))
    assert scaled.polynomial == (0, -24, 8)
    assert scaled.bound_over_pi == Fraction(7, 4)
    with pytest.raises(ValueError, match="tail"):
        verify_witness({0: -12, 4: 1}, Fraction(299, 100))


def test_origin_zero_and_positive_leading_coefficient_required():
    for coefficients in ({0: 0}, {4: 1}, {0: 12, 4: -1}):
        with pytest.raises(ValueError):
            verify_witness(coefficients, 3)


def test_sparse_sampling_misses_negative_interior():
    # H_8(r)-1680 is zero at 0, positive at t=10 and t=100,
    # but negative at t=1, where t=r^2.
    with pytest.raises(ValueError, match="tail"):
        verify_witness({0: -1680, 8: 1}, 0)
    assert verify_witness({0: -1680, 8: 1}, 10).radius_squared == 10


def test_repeated_roots_and_boundary_roots():
    # (t-1)^2(t-2)^2 and (t-1)^3(t-2), respectively.
    assert _nonnegative_tail((4, -12, 13, -6, 1), Fraction(0))
    assert not _nonnegative_tail((2, -7, 9, -5, 1), Fraction(0))
    assert _nonnegative_tail((2, -7, 9, -5, 1), Fraction(2))
    assert not _nonnegative_tail((2, -7, 9, -5, 1), Fraction(1))


@pytest.mark.parametrize("coefficients,radius", [
    ({2: 1}, 3), ({-4: 1}, 3), ({36: 1}, 3),
    ({0: -12, 4: 1.0}, 3), ({0: -12, 4: True}, 3),
    ({0: -12, 4: 1}, -1), ({0: -12, 4: 1}, 3.0),
    ({0: -(2**40), 4: 1}, 3), ({0: -12, 4: 1}, Fraction(1, 2**40)),
])
def test_malformed_inputs_are_rejected(coefficients, radius):
    with pytest.raises(ValueError):
        verify_witness(coefficients, radius)
