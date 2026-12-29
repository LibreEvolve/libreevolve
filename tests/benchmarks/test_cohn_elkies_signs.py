"""Exact, offline tests for the radial polynomial sign verifier."""
from fractions import Fraction as F
import inspect
import random
from typing import get_type_hints

from libreevolve.problems.benchmarks import cohn_elkies

import numpy as np
import pytest

from libreevolve.problems.benchmarks.cohn_elkies import (
    _laguerre_factors,
    _nonnegative_on_halfline,
    verify_signs,
)


def test_laguerre_recurrence_and_fourier_signs():
    # In d=4, L_0=1, L_1=2-x, L_2=3-3x+x²/2.
    assert _laguerre_factors([F(1), F(2), F(3)], 4) == (
        (F(14), F(-11), F(3, 2)), (F(6), F(-7), F(3, 2))
    )


def test_dimension_eight_linear_witness():
    # 1 + L_1^3(x) = 5-x, transform = x-3.
    result = verify_signs([1, 1], 8, F(5))
    assert result.status == "invalid"
    # The transformed normalization at zero is -3, so use 5+L_1 instead.
    result = verify_signs([5, 1], 8, F(9))
    assert result.status == "valid"


@pytest.mark.parametrize("coefficients, cutoff", [
    ([F(np.int64(5)), 1], 9),
    ([5, 1], F(9, np.int64(1))),
    # The constant term 9 * 2**60 exceeds the signed 64-bit range.
    ([F(np.int64(5 << 60)), 1 << 60], 9),
])
def test_fraction_with_numpy_integer_components(coefficients, cutoff):
    assert verify_signs(coefficients, 8, cutoff).status == "valid"


def test_double_root_and_narrow_negative_interval():
    assert _nonnegative_on_halfline((F(1), F(-2), F(1)), F(0), 100) == "valid"
    # (x-1)^2 - 1/10^12 is negative only in a very narrow interval.
    assert _nonnegative_on_halfline((F(1) - F(1, 10**12), F(-2), F(1)), F(0), 100) == "invalid"


def test_exhausted_budget_is_inconclusive():
    # Four distinct positive roots require subdivision to classify.
    assert _nonnegative_on_halfline((F(24), F(-50), F(35), F(-10), F(1)), F(0), 0) == "inconclusive"
    assert verify_signs([-4, -4, 1, 1], 8, 1, max_intervals=0).status == "inconclusive"


@pytest.mark.parametrize("cutoff, status, skipped_step", [
    (10**6, "invalid", "_remainder"),
    (10**10, "inconclusive", "_variations"),
])
def test_large_denominator_input_stops_before_root_isolation(
    monkeypatch, cutoff, status, skipped_step,
):
    rng = random.Random(800)
    coefficients = [10**12, *(F(1, rng.getrandbits(250) | 1) for _ in range(11))]

    def unexpected_sturm_step(*args):
        pytest.fail(f"{skipped_step} reached for the large-denominator input")

    monkeypatch.setattr(cohn_elkies, skipped_step, unexpected_sturm_step)
    # At the smaller cutoff, f is still positive. At the larger one, the
    # initial checks pass and the Sturm arithmetic reaches its limit.
    assert verify_signs(coefficients, 8, cutoff, max_intervals=0).status == status


def test_small_arithmetic_budget_checks_intermediate_products(monkeypatch):
    # Dividing x² + 7x + 10 by 2x + 7 yields a remainder of -9/4.
    # Its numerator fits in four bits, but the product 49/4 does not.
    polynomial = (F(10), F(7), F(1))
    assert _nonnegative_on_halfline(polynomial, F(0), 0) == "valid"
    monkeypatch.setattr(cohn_elkies, "_MAX_STURM_BITS", 4)
    assert _nonnegative_on_halfline(polynomial, F(0), 0) == "inconclusive"


def test_invalid_sign_takes_precedence_over_arithmetic_exhaustion(monkeypatch):
    monkeypatch.setattr(cohn_elkies, "_MAX_STURM_BITS", 3)
    assert verify_signs([12, 1], 8, 16).status == "inconclusive"
    assert verify_signs([12, 1], 8, 15).status == "invalid"
    assert verify_signs([20, 0, -1], 8, 100).status == "invalid"


def test_negative_right_side_of_cutoff_root_precedes_arithmetic_exhaustion(monkeypatch):
    monkeypatch.setattr(cohn_elkies, "_MAX_STURM_BITS", 3)
    # (x-1)(x-2) is negative just right of 1. The product 9/4 in its
    # Sturm division would otherwise exceed the three-bit limit.
    assert _nonnegative_on_halfline((F(2), F(-3), F(1)), F(1), 0) == "invalid"


def test_invalid_tails_and_origin():
    assert verify_signs([1], 8, F(1)).status == "invalid"
    assert verify_signs([0, 1], 8, F(4)).status == "invalid"
    assert verify_signs([4, 1], 8, F(8)).status == "invalid"
    assert verify_signs([20, 0, -1], 8, F(100)).status == "invalid"
    assert _nonnegative_on_halfline((F(1), F(-1)), F(0), 100) == "invalid"


@pytest.mark.parametrize("coeffs, dimension, cutoff", [
    ([], 8, 1), ([True], 8, 1), ([1.0], 8, 1), ([1], True, 1),
    ([1], 3, 1), ([1], 8, -1), ([1], 8, 1.0), ([1] * 34, 8, 1),
    ([1 << 257], 8, 1), ([1], 8, F(1, 1 << 257)),
])
def test_invalid_inputs(coeffs, dimension, cutoff):
    assert verify_signs(coeffs, dimension, cutoff).status == "invalid"


@pytest.mark.parametrize("dimension", [4, 8, 24])
def test_linear_witness_in_each_dimension(dimension):
    a = dimension // 2
    # f=(2a+1)-x and its Fourier transform is 1+x.
    assert verify_signs([a + 1, 1], dimension, 2 * a + 1).status == "valid"
    assert verify_signs([a + 1, 1], dimension, 2 * a).status == "invalid"


def test_endpoint_roots_and_invalid_budget():
    # x(x-1)(x-2): the interval right of the start is positive, but
    # a negative interval lies between the other two roots.
    assert _nonnegative_on_halfline((F(0), F(2), F(-3), F(1)), F(0), 100) == "invalid"
    assert verify_signs([5, 1], 8, 9, max_intervals=-1).status == "invalid"
    assert verify_signs([5, 1], 8, 9, max_intervals=True).status == "invalid"


def test_verifier_functions_have_resolvable_type_contracts():
    for name, function in inspect.getmembers(cohn_elkies, inspect.isfunction):
        if function.__module__ != cohn_elkies.__name__:
            continue
        hints = get_type_hints(function)
        assert set(hints) == {*inspect.signature(function).parameters, "return"}, name
