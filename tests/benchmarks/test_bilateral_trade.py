from fractions import Fraction as F

import numpy as np
import pytest

from libreevolve.problems.benchmarks.bilateral_trade.validate import (
    distribution_from_cdf,
    equal_revenue_buyer,
    score,
)


def test_cdf_and_equal_revenue_terminal_mass():
    seller = distribution_from_cdf([0, 1, 3], [F(1, 4), F(1, 4), 1])
    assert seller == ((F(0), F(1, 4)), (F(1), F(0)), (F(3), F(3, 4)))
    assert equal_revenue_buyer(3) == (
        (F(1), F(1, 2)), (F(2), F(1, 6)), (F(3), F(1, 3))
    )
    assert equal_revenue_buyer(1) == ((F(1), F(1)),)


@pytest.mark.parametrize("support,cdf", [
    ([], []), ([1], []), ([1, 1], [F(1, 2), 1]),
    ([2, 1], [F(1, 2), 1]), ([0, 1], [F(3, 4), F(1, 2)]),
    ([0, 1], [-1, 1]), ([0, 1], [F(1, 2), F(3, 2)]),
    ([0, 1], [0, F(9, 10)]), ([0], [float('nan')]),
    ([float('inf')], [1]),
])
def test_invalid_cdf(support, cdf):
    with pytest.raises((ValueError, TypeError)):
        distribution_from_cdf(support, cdf)


@pytest.mark.parametrize("horizon", [0, -1, 1.5, True])
def test_invalid_horizon(horizon):
    with pytest.raises((ValueError, TypeError)):
        equal_revenue_buyer(horizon)


def test_point_masses_and_no_trade():
    result = score(distribution_from_cdf([1], [1]), distribution_from_cdf([3], [1]))
    assert (result.first_best, result.random_offerer, result.fb_over_ro) == (2, 2, 1)
    result = score(distribution_from_cdf([3], [1]), distribution_from_cdf([1], [1]))
    assert (result.first_best, result.random_offerer, result.fb_over_ro) == (0, 0, None)
    result = score(distribution_from_cdf([1], [1]), distribution_from_cdf([1], [1]))
    assert (result.first_best, result.random_offerer, result.fb_over_ro) == (0, 0, None)


def test_numpy_integer_inputs_use_exact_python_arithmetic():
    seller = [(np.int64(-(2**62)), np.int64(1))]
    buyer = [(np.int64(2**62), np.int64(1))]
    expected = score([(-(2**62), 1)], [(2**62, 1)])
    assert expected.first_best == 2**63
    assert score(seller, buyer) == expected

    numpy_seller = distribution_from_cdf([np.int64(0)], [np.int64(1)])
    python_seller = distribution_from_cdf([0], [1])
    assert type(numpy_seller[0][0].numerator) is int
    assert type(numpy_seller[0][1].numerator) is int
    result = score(numpy_seller, equal_revenue_buyer(50))
    assert result == score(python_seller, equal_revenue_buyer(50))
    assert result.fb_over_ro == 1


def test_buyer_offer_tie_uses_lowest_price():
    seller = distribution_from_cdf([0, 1], [F(1, 2), 1])
    buyer = distribution_from_cdf([2], [1])
    result = score(seller, buyer)
    assert result.first_best == F(3, 2)
    assert result.seller_offering == F(3, 2)
    assert result.buyer_offering == 1
    assert result.random_offerer == F(5, 4)
    assert result.fb_over_ro == F(6, 5)


def test_seller_offer_tie_uses_lowest_price():
    seller = distribution_from_cdf([0], [1])
    buyer = distribution_from_cdf([1, 3], [F(3, 4), 1])
    result = score(seller, buyer)
    assert result.first_best == F(3, 2)
    assert result.seller_offering == F(3, 2)
    assert result.buyer_offering == F(3, 2)
    assert result.fb_over_ro == 1


@pytest.mark.parametrize("distribution", [(), ((0, -1), (1, 2)), ((0, F(1, 2)),), ((1, 1), (1, 0)), ((2, 0), (1, 1))])
def test_score_rejects_invalid_distributions(distribution):
    valid = distribution_from_cdf([1], [1])
    with pytest.raises((ValueError, TypeError)):
        score(distribution, valid)
    with pytest.raises((ValueError, TypeError)):
        score(valid, distribution)
