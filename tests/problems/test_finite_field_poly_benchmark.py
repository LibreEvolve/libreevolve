"""Offline tests of exact finite-field polynomial verification."""
from collections.abc import Sequence
from itertools import product

import pytest

from libreevolve.problems.benchmarks.finite_field_poly import verify_polynomial


def test_issue_examples_and_eligibility():
    primitive = verify_polynomial([1, 0, 1, 1, 1, 0, 0, 0, 1], 2)
    assert primitive.status == "primitive" and primitive.weight == 5
    assert primitive.eligible and primitive.irreducible and primitive.primitive
    reducible = verify_polynomial([1, 0, 0, 0, 1], 2)
    assert reducible.status == "reducible" and not reducible.eligible
    coefficients = [1, 1, 1, 1, 1]
    result = verify_polynomial(coefficients, 2)
    assert result.status == "irreducible" and result.weight == 5
    assert result.eligible and not result.primitive
    assert not verify_polynomial(coefficients, 2, require_primitive=True).eligible


@pytest.mark.parametrize("coefficients,p,require", [
    ([], 2, False), ([1], 2, False), ([1, 0], 2, False),
    ([1, 2, 1], 2, False), ([-1, 1], 3, False),
    ([True, 1], 2, False), ([1.0, 1], 2, False),
    ([1] * 33, 2, False), ([1, 1], True, False),
    (range(2**100), 2, False),
    (memoryview(bytes(1)).cast("B", shape=[]), 2, False),
    (memoryview(bytes(4)).cast("B", shape=[2, 2]), 2, False),
    ([1, 1], 7, False), ([1, 1], 2, 1),
    ("11", 2, False), (None, 2, False),
])
def test_malformed_inputs(coefficients, p, require):
    result = verify_polynomial(coefficients, p, require_primitive=require)
    assert result.status == "invalid_input"
    assert not result.eligible and result.weight is None and result.diagnostic


def test_unreadable_memoryviews():
    from ctypes import c_int

    released = memoryview(bytes(2))
    released.release()
    for view in (released, memoryview((c_int * 2)(1, 1))):
        result = verify_polynomial(view, 2)
        assert result.status == "invalid_input"
        assert not result.eligible and result.weight is None and result.diagnostic


def test_forward_only_sequence():
    class ForwardOnly(Sequence):
        def __len__(self):
            return 2

        def __getitem__(self, index):
            if index in (0, 1):
                return 1
            raise IndexError(index)

    assert verify_polynomial(ForwardOnly(), 2) == verify_polynomial([1, 1], 2)


def test_unreadable_sequence_length():
    class InvalidLength(list):
        def __len__(self):
            return None

    result = verify_polynomial(InvalidLength([1, 1]), 2)
    assert result.status == "invalid_input"
    assert result.weight is None and not result.eligible
    assert result.diagnostic == "coefficients must be readable"


@pytest.mark.parametrize("value", ["invalid", None, float("inf")])
def test_coefficient_read_conversion_error(value):
    class Unreadable(Sequence):
        def __len__(self):
            return 2

        def __getitem__(self, index):
            if index == 0:
                return 1
            return int(value)

    result = verify_polynomial(Unreadable(), 2)
    assert result.status == "invalid_input"
    assert result.weight is None and not result.eligible
    assert result.diagnostic == "coefficients must be readable"


@pytest.mark.parametrize("items", [[], [1], [1, 1, 1]])
def test_inconsistent_coefficient_count(items):
    class Miscounted(list):
        def __len__(self):
            return 2

    result = verify_polynomial(Miscounted(items), 2)
    assert result.status == "invalid_input"
    assert not result.eligible and result.weight is None and result.diagnostic


def test_stops_after_first_extra_coefficient():
    class Overlong(list):
        def __iter__(self):
            yield from super().__iter__()
            yield 1
            pytest.fail("read beyond the first extra coefficient")

    assert verify_polynomial(Overlong([1, 1]), 2).status == "invalid_input"


def test_flat_integer_memoryview():
    assert verify_polynomial(memoryview(bytes([1, 1])), 2) == verify_polynomial([1, 1], 2)


def test_oversized_sequence_has_degree_diagnostic():
    result = verify_polynomial(range(2**100), 2)
    assert result.diagnostic == "degree must be between 1 and 31"


def _remainder(poly, divisor, p):
    poly = list(poly)
    while len(poly) >= len(divisor):
        scale = poly[-1] * pow(divisor[-1], -1, p) % p
        shift = len(poly) - len(divisor)
        for i, value in enumerate(divisor):
            poly[i + shift] = (poly[i + shift] - scale * value) % p
        while poly and poly[-1] == 0:
            poly.pop()
    return tuple(poly)


def _direct_status(coeffs, p):
    degree = len(coeffs) - 1
    for d in range(1, degree // 2 + 1):
        for lower in product(range(p), repeat=d):
            if not _remainder(coeffs, (*lower, 1), p):
                return "reducible"
    x = _remainder((0, 1), coeffs, p)
    power = (1,)
    for order in range(1, p**degree):
        shifted = (0, *power)
        power = _remainder(shifted, coeffs, p)
        if power == (1,):
            return "primitive" if order == p**degree - 1 else "irreducible"
    assert not x  # x itself is zero, hence has no multiplicative order.
    return "irreducible"


@pytest.mark.parametrize("p,max_degree", [(2, 5), (3, 3), (5, 3)])
def test_exhaustive_small_monic_polynomials(p, max_degree):
    for degree in range(1, max_degree + 1):
        for lower in product(range(p), repeat=degree):
            coefficients = (*lower, 1)
            expected = _direct_status(coefficients, p)
            result = verify_polynomial(coefficients, p)
            assert result.status == expected, (p, coefficients)
            assert result.weight == sum(c != 0 for c in coefficients)
            assert result.eligible == (expected != "reducible")
            assert verify_polynomial(coefficients, p, require_primitive=True).eligible == (expected == "primitive")


def _is_prime_64(n):
    """Deterministic Miller–Rabin bases for integers below 2**64."""
    if n < 2:
        return False
    for prime in (2, 3, 5, 7, 11, 13, 17, 19, 23, 29, 31, 37):
        if n % prime == 0:
            return n == prime
    d = n - 1
    s = 0
    while d % 2 == 0:
        d //= 2
        s += 1
    for base in (2, 325, 9375, 28178, 450775, 9780504, 1795265022):
        value = pow(base % n, d, n)
        if value in (0, 1, n - 1):
            continue
        for _ in range(s - 1):
            value = value * value % n
            if value == n - 1:
                break
        else:
            return False
    return True


def test_group_factors_are_complete_and_prime():
    from libreevolve.problems.benchmarks.finite_field_poly import _GROUP_FACTORS

    for p, entries in _GROUP_FACTORS.items():
        assert len(entries) == 31
        for degree, factors in enumerate(entries, 1):
            remaining = p**degree - 1
            assert len(factors) == len(set(factors))
            for factor in factors:
                assert factor < 2**64 and _is_prime_64(factor)
                assert remaining % factor == 0
                while remaining % factor == 0:
                    remaining //= factor
            assert remaining == 1


def test_maximum_supported_degree():
    for p in (2, 3, 5):
        result = verify_polynomial([1, 1] + [0] * 29 + [1], p)
        assert result.status in ("reducible", "irreducible", "primitive")
        assert result.weight == 3
