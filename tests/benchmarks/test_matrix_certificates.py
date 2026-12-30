"""Approximate input is explicitly snapped before exact matrix certification."""

from fractions import Fraction

import pytest

from libreevolve.problems.benchmarks.matrix_certification import (
    CertificationFailure as F,
    MatrixDecomposition,
    certify_decomposition,
)
from libreevolve.problems.benchmarks.matrix_cascade_fixture import strassen_decomposition
from libreevolve.problems.examples.matrix_multiplication.certificates import (
    certify_approximate_decomposition,
)


def _approximate(base, field="Z"):
    def perturb(factors):
        return [[float(value) + (1e-5 if (r + c) % 2 else -1e-5)
                 for c, value in enumerate(row)] for r, row in enumerate(factors)]

    return MatrixDecomposition(base.n, base.m, base.p, field, base.claimed_rank,
                               perturb(base.u), perturb(base.v), perturb(base.w))


def _replace(candidate, *, u=None, v=None, w=None):
    return MatrixDecomposition(candidate.n, candidate.m, candidate.p, candidate.field,
                               candidate.claimed_rank,
                               candidate.u if u is None else u,
                               candidate.v if v is None else v,
                               candidate.w if w is None else w)


def test_perturbed_strassen_snaps_and_certifies_only_returned_exact_witness():
    result = certify_approximate_decomposition(_approximate(strassen_decomposition()), tolerance=0.001)
    assert result.certificate.certified
    assert result.exact_decomposition.field == "Z"
    assert result.certificate.decomposition_sha256 == certify_decomposition(
        result.exact_decomposition
    ).decomposition_sha256
    assert result.near_integrality.shape == (2, 2, 2)
    assert result.near_integrality.rank == 7
    assert result.near_integrality.max_distance == "0.000010"


def test_outside_tolerance_is_rejected():
    candidate = _approximate(strassen_decomposition())
    u = [list(row) for row in candidate.u]
    u[0][0] = 0.1
    candidate = _replace(candidate, u=u)
    with pytest.raises(ValueError, match="outside"):
        certify_approximate_decomposition(candidate, tolerance=0.01)


def test_ambiguous_quarter_integer_is_rejected():
    candidate = _approximate(strassen_decomposition())
    u = [list(row) for row in candidate.u]
    u[0][0] = 0.25
    candidate = _replace(candidate, u=u)
    with pytest.raises(ValueError, match="ambiguous"):
        certify_approximate_decomposition(candidate, tolerance=0.25)


def test_close_but_wrong_snapped_tensor_fails_exact_reconstruction():
    candidate = _approximate(strassen_decomposition())
    w = [list(row) for row in candidate.w]
    w[0][0] = 0.00001
    candidate = _replace(candidate, w=w)
    result = certify_approximate_decomposition(candidate, tolerance=0.001)
    assert not result.certificate.certified
    assert result.certificate.reason is F.RECONSTRUCTION_MISMATCH


def test_gaussian_components_snap_independently_and_exact_parser_stays_strict():
    base = strassen_decomposition("C")
    exact_u = [list(row) for row in base.u]
    exact_w = [list(row) for row in base.w]
    exact_u[0] = [Fraction(x, 2) for x in exact_u[0]]
    exact_w[0] = [2 * x for x in exact_w[0]]
    candidate = MatrixDecomposition(
        base.n, base.m, base.p, base.field, base.claimed_rank,
        [[[float(x) + 0.00001, 0.00001] for x in row] for row in exact_u],
        [[[float(x), -0.00001] for x in row] for row in base.v],
        [[[float(x), 0.00001] for x in row] for row in exact_w],
    )
    result = certify_approximate_decomposition(candidate, tolerance=0.001)
    assert result.exact_decomposition.field == "C"
    assert result.certificate.certified
    assert result.exact_decomposition.u[0][0] == [Fraction(1, 2), Fraction(0)]
    assert certify_decomposition(candidate).reason is F.NON_EXACT_COEFFICIENT


def test_half_integer_denominator_not_invertible_in_declared_finite_field():
    candidate = _approximate(strassen_decomposition("F2"), field="F2")
    u = [list(row) for row in candidate.u]
    u[0][0] = 0.50001
    candidate = _replace(candidate, u=u)
    result = certify_approximate_decomposition(candidate, tolerance=0.001)
    assert not result.certificate.certified
    assert result.certificate.reason is F.COEFFICIENT_OUTSIDE_FIELD


@pytest.mark.parametrize("value", [float("nan"), float("inf"), complex(float("inf"), 0)])
def test_non_finite_components_rejected(value):
    candidate = _approximate(strassen_decomposition())
    u = [list(row) for row in candidate.u]
    u[0][0] = value
    candidate = _replace(candidate, u=u)
    with pytest.raises(ValueError, match="finite"):
        certify_approximate_decomposition(candidate, tolerance=0.001)


def _one_by_one(field, u=1, v=1, w=1):
    return MatrixDecomposition(1, 1, 1, field, 1, [[u]], [[v]], [[w]])


def test_integral_float_preserves_its_residue_at_zero_tolerance():
    result = certify_approximate_decomposition(
        _one_by_one("F7", u=float(2**60), v=2, w=1), tolerance=0
    )
    assert result.exact_decomposition.u == [[Fraction(2**60)]]
    assert not result.certificate.certified
    assert result.certificate.reason is F.RECONSTRUCTION_MISMATCH


def test_large_float_quarter_tie_is_rejected():
    with pytest.raises(ValueError, match="ambiguous"):
        certify_approximate_decomposition(
            _one_by_one("F3", u=2**49 + 0.25, v=2), tolerance=0.21
        )


def test_large_float_distance_uses_exact_value_for_tolerance_and_record():
    candidate = _one_by_one("F3", u=2**49 + 0.125, v=2)
    with pytest.raises(ValueError, match="outside"):
        certify_approximate_decomposition(candidate, tolerance=0.11)
    result = certify_approximate_decomposition(candidate, tolerance=0.125)
    assert result.certificate.certified
    assert result.near_integrality.max_distance == "0.125000"


def test_float_tolerance_uses_exact_value():
    result = certify_approximate_decomposition(
        _one_by_one("C", u=0.1, v=10), tolerance=0.1, precision=2
    )
    assert result.near_integrality.tolerance == "0.10"
    result = certify_approximate_decomposition(
        _one_by_one("C"), tolerance=0.015, precision=2
    )
    assert result.near_integrality.tolerance == "0.01"


def test_snapping_is_exact_for_large_integers_and_low_decimal_precision():
    from decimal import localcontext

    for precision in (2, 28):
        with localcontext() as context:
            context.prec = precision
            value = 10**28 + 1
            result = certify_approximate_decomposition(
                _one_by_one("F2", u=value), tolerance=0, precision=6
            )
            assert result.exact_decomposition.u == [[Fraction(value)]]
            assert result.near_integrality.max_distance == "0.000000"
            assert result.certificate.certified
            result = certify_approximate_decomposition(
                _one_by_one("C", u=0.50001, v=2), tolerance=0.00001
            )
            assert result.exact_decomposition.u == [[Fraction(1, 2)]]
            assert result.near_integrality.max_distance == "0.499990"
            assert result.certificate.certified
            with pytest.raises(ValueError, match="outside"):
                certify_approximate_decomposition(
                    _one_by_one("C", u=0.50001), tolerance=0.000009
                )


@pytest.mark.parametrize("field,label,modulus", [
    ("Z", "Z", None), ("C", "Q(i)", None),
    ("F2", "F_p", 2), ("F3", "F_p", 3),
])
def test_diagnostic_field_matches_declared_field(field, label, modulus):
    result = certify_approximate_decomposition(_one_by_one(field), tolerance=0)
    assert result.certificate.certified
    assert result.near_integrality.field.label == label
    assert result.near_integrality.field.modulus == modulus
    assert result.near_integrality.field.certification_field == field


def test_rational_field_without_record_representation_is_rejected():
    with pytest.raises(ValueError, match="does not support field Q"):
        certify_approximate_decomposition(_one_by_one("Q"), tolerance=0)


@pytest.mark.parametrize("precision,tolerance,expected_count", [
    (0, 0.001, 3), (1, 0.001, 2), (1, 0.049, 2),
])
def test_near_count_uses_recorded_precision(precision, tolerance, expected_count):
    result = certify_approximate_decomposition(
        _one_by_one("C", u=0.5, v=2), tolerance=tolerance, precision=precision
    )
    assert result.certificate.certified
    assert result.near_integrality.near_count == expected_count
    assert result.near_integrality.coefficient_count == 3
