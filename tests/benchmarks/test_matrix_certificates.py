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
