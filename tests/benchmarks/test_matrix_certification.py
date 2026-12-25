"""Tests for the exact matrix multiplication scheme certifier.

All positive schemes are classical published decompositions (naive, Strassen
1969, Laderman 1976 and Kronecker products of them) or field-specific
rescalings of those. No new rank result is claimed.
"""

from __future__ import annotations

from fractions import Fraction
import json
from pathlib import Path
import runpy

import pytest

from libreevolve.problems.benchmarks import matrix_certification as mc
from libreevolve.problems.benchmarks.matrix_cascade_fixture import (
    STRASSEN_TERMS,
    strassen_decomposition,
)
from libreevolve.problems.benchmarks.matrix_certification import (
    CertificationFailure as F,
    MatrixDecomposition,
    certify_decomposition,
    certify_record,
    naive_decomposition,
    verify_certificate_record,
)
from libreevolve.problems.benchmarks.tensor_rank_witness import (
    TensorRankWitness,
    verify_witness,
)
from tests.benchmarks.test_matrix_rank_witness import laderman_witness


def _strassen(field: str = "Z") -> MatrixDecomposition:
    return strassen_decomposition(field)


def _with(decomposition: MatrixDecomposition, **changes) -> MatrixDecomposition:
    values = {
        "n": decomposition.n,
        "m": decomposition.m,
        "p": decomposition.p,
        "field": decomposition.field,
        "claimed_rank": decomposition.claimed_rank,
        "u": decomposition.u,
        "v": decomposition.v,
        "w": decomposition.w,
    }
    values.update(changes)
    return MatrixDecomposition(**values)


def _deep(rows):
    return [list(row) for row in rows]


def kronecker(first: MatrixDecomposition, second: MatrixDecomposition) -> MatrixDecomposition:
    """Scheme for <n1 n2, m1 m2, p1 p2> from two schemes (block recursion)."""

    n1, m1, p1 = first.n, first.m, first.p
    n2, m2, p2 = second.n, second.m, second.p

    def block(f1, f2, rows1, cols1, rows2, cols2):
        out = []
        for r1 in f1:
            for r2 in f2:
                row = [0] * (rows1 * rows2 * cols1 * cols2)
                for i1 in range(rows1):
                    for j1 in range(cols1):
                        x = r1[i1 * cols1 + j1]
                        if x == 0:
                            continue
                        for i2 in range(rows2):
                            for j2 in range(cols2):
                                y = r2[i2 * cols2 + j2]
                                index = (i1 * rows2 + i2) * (cols1 * cols2) + j1 * cols2 + j2
                                row[index] = x * y
                out.append(row)
        return out

    u = block(first.u, second.u, n1, m1, n2, m2)
    v = block(first.v, second.v, m1, p1, m2, p2)
    w = block(first.w, second.w, n1, p1, n2, p2)
    return MatrixDecomposition(n1 * n2, m1 * m2, p1 * p2, "Z", len(u), u, v, w)


def _laderman() -> MatrixDecomposition:
    witness = laderman_witness()
    return MatrixDecomposition(3, 3, 3, "Z", 23, witness.u, witness.v, witness.w)


# --- positive certification ---------------------------------------------------


@pytest.mark.parametrize("field", ["Z", "Q", "C", "F2", "F3", "F7"])
def test_strassen_certifies_over_every_field(field):
    cert = certify_decomposition(_strassen(field), expected_shape=(2, 2, 2), max_rank=7)
    assert cert.certified, cert.detail
    assert cert.reason is None
    assert cert.claimed_rank == cert.effective_rank == 7
    assert cert.field == field
    record = cert.to_record()
    assert record["schema"] == mc.CERTIFICATE_SCHEMA
    assert record["arithmetic"] == "exact"
    json.dumps(record, allow_nan=False)


@pytest.mark.parametrize("shape", [(1, 1, 1), (2, 3, 4), (3, 3, 3), (3, 2, 1)])
def test_naive_scheme_certifies(shape):
    cert = certify_decomposition(naive_decomposition(*shape))
    assert cert.certified and cert.claimed_rank == shape[0] * shape[1] * shape[2]


def test_laderman_rank23_certifies():
    cert = certify_decomposition(_laderman(), expected_shape=(3, 3, 3), max_rank=23)
    assert cert.certified, cert.detail


def test_two_level_strassen_rank49_for_4x4():
    scheme = kronecker(_strassen(), _strassen())
    cert = certify_decomposition(scheme, expected_shape=(4, 4, 4), max_rank=49)
    assert cert.certified, cert.detail
    assert cert.claimed_rank == 49
    over = certify_decomposition(scheme, max_rank=48)
    assert over.reason is F.RANK_EXCEEDS_BOUND


def test_gaussian_rational_scheme_needs_complex_arithmetic():
    # u_r * i and v_r * (-i) multiply back to 1, so this is Strassen over Q(i)
    # with genuinely complex coefficients.
    s = _strassen("C")
    u = [[[0, x] for x in row] for row in s.u]
    v = [[[0, -x] for x in row] for row in s.v]
    cert = certify_decomposition(_with(s, u=u, v=v))
    assert cert.certified, cert.detail
    # u * i and v * i gives -1 per term: exactly wrong, not approximately right.
    bad = certify_decomposition(_with(s, u=u, v=[[[0, x] for x in row] for row in s.v]))
    assert bad.reason is F.RECONSTRUCTION_MISMATCH
    # Complex pairs are outside Q.
    outside = certify_decomposition(_with(s, field="Q", u=u, v=v))
    assert outside.reason is F.COEFFICIENT_OUTSIDE_FIELD


def test_rational_coefficients_and_strings_are_exact():
    s = _strassen("Q")
    u = _deep(s.u)
    w = _deep(s.w)
    # Scale term 0 by 1/3 on u and 3 on w: the product is unchanged.
    u[0] = [Fraction(x, 3) for x in u[0]]
    w[0] = [str(3 * x) for x in w[0]]
    assert certify_decomposition(_with(s, u=u, w=w)).certified
    record_u = [["1/3" if x else 0 for x in u[0]]] + u[1:]
    record = _with(s, u=record_u, w=w).to_record()
    assert certify_record(json.loads(json.dumps(record))).certified


def test_field_specific_schemes():
    s = _strassen("F2")
    flipped = [[abs(x) for x in row] for row in s.w]
    assert certify_decomposition(_with(s, w=flipped)).certified
    assert certify_decomposition(_with(s, field="Z", w=flipped)).reason is F.RECONSTRUCTION_MISMATCH
    # 1/2 exists in F3 (it is 2) but 1/3 does not.
    f3 = _strassen("F3")
    u = _deep(f3.u)
    w = _deep(f3.w)
    u[0] = ["1/2" if x else 0 for x in u[0]]
    w[0] = [2 * x for x in w[0]]
    assert certify_decomposition(_with(f3, u=u, w=w)).certified
    u[0] = ["1/3" if x else 0 for x in u[0]]
    assert certify_decomposition(_with(f3, u=u)).reason is F.COEFFICIENT_OUTSIDE_FIELD


def test_strassen_terms_match_bundled_candidate():
    root = Path(mc.__file__).resolve().parents[1] / "examples" / "matrix_multiplication"
    solve = runpy.run_path(str(root / "benchmark_candidates" / "strassen_rank7.py"))["solve"]
    assert [[list(f) for f in t] for t in STRASSEN_TERMS] == solve(2)


def test_agrees_with_independent_tensor_rank_witness_verifier():
    cases = [
        _strassen(),
        _laderman(),
        naive_decomposition(2, 3, 2),
        kronecker(_strassen(), naive_decomposition(1, 2, 1)),
    ]
    broken = _deep(_strassen().w)
    broken[3][2] = 0
    cases.append(_with(_strassen(), w=broken))
    for scheme in cases:
        ours = certify_decomposition(scheme)
        theirs = verify_witness(
            TensorRankWitness.from_factors(scheme.n, scheme.m, scheme.p, scheme.u, scheme.v, scheme.w),
            "Z",
        )
        assert ours.certified == theirs.valid
        assert ours.mismatch_count == theirs.mismatch_count


# --- negative certification (typed reasons) -----------------------------------


def test_wrong_factors_fail_with_reconstruction_mismatch():
    w = _deep(_strassen().w)
    w[1][3] = 1
    cert = certify_decomposition(_with(_strassen(), w=w))
    assert not cert.certified
    assert cert.reason is F.RECONSTRUCTION_MISMATCH
    assert cert.mismatch_count > 0 and cert.first_mismatch is not None
    assert cert.decomposition_sha256 is not None


def test_wrong_shape_fails_typed():
    assert (
        certify_decomposition(_strassen(), expected_shape=(2, 2, 3)).reason is F.SHAPE_MISMATCH
    )
    u = _deep(_strassen().u)
    u[2] = u[2][:3]
    assert certify_decomposition(_with(_strassen(), u=u)).reason is F.SHAPE_MISMATCH
    # Strassen factors declared as a <2,2,3> scheme: v and w widths are wrong.
    assert certify_decomposition(_with(_strassen(), p=3)).reason is F.SHAPE_MISMATCH
    for bad in (0, -1, True, 2.0, mc.MAX_DIMENSION + 1):
        assert certify_decomposition(_with(_strassen(), n=bad)).reason is F.SHAPE_MISMATCH


def test_claimed_rank_below_factors_used():
    naive = naive_decomposition(2, 2, 2)
    cert = certify_decomposition(_with(naive, claimed_rank=7))
    assert not cert.certified
    assert cert.reason is F.CLAIMED_RANK_BELOW_FACTORS
    assert cert.claimed_rank == 7


def test_claimed_rank_above_or_uneven_factor_counts():
    assert (
        certify_decomposition(_with(_strassen(), claimed_rank=8)).reason
        is F.FACTOR_COUNT_MISMATCH
    )
    s = _strassen()
    assert (
        certify_decomposition(_with(s, w=list(s.w)[:6])).reason is F.FACTOR_COUNT_MISMATCH
    )


@pytest.mark.parametrize(
    "value",
    [1.0, 1.0000000001, 0.5, float("nan"), complex(1, 0), True, None, "1.0", "1e0", "0x1"],
)
def test_float_and_non_exact_coefficients_fail(value):
    u = _deep(_strassen("Q").u)
    u[0][0] = value
    cert = certify_decomposition(_with(_strassen("Q"), u=u))
    assert not cert.certified
    assert cert.reason is F.NON_EXACT_COEFFICIENT


def test_float_only_near_solution_fails_even_where_floats_round_correctly():
    # Every coefficient is the float equal to Strassen's integer: a float
    # check would pass; the exact certifier refuses the representation.
    s = _strassen("Q")
    as_floats = _with(
        s,
        u=[[float(x) for x in row] for row in s.u],
        v=[[float(x) for x in row] for row in s.v],
        w=[[float(x) for x in row] for row in s.w],
    )
    assert certify_decomposition(as_floats).reason is F.NON_EXACT_COEFFICIENT
    # The same tiny perturbation written exactly is caught by reconstruction.
    u = _deep(s.u)
    u[0][0] = Fraction(10**12 + 1, 10**12)
    cert = certify_decomposition(_with(s, u=u))
    assert cert.reason is F.RECONSTRUCTION_MISMATCH


def test_coefficients_outside_declared_field():
    u = _deep(_strassen().u)
    u[0][0] = "1/2"
    assert certify_decomposition(_with(_strassen(), u=u)).reason is F.COEFFICIENT_OUTSIDE_FIELD
    u[0][0] = Fraction(1, 2)
    assert certify_decomposition(_with(_strassen(), u=u)).reason is F.COEFFICIENT_OUTSIDE_FIELD


@pytest.mark.parametrize("field", ["R", "F1", "F4", "F9", "GF2", "", None, 2, "F" + "9" * 11])
def test_unsupported_fields(field):
    assert certify_decomposition(_with(_strassen(), field=field)).reason is F.UNSUPPORTED_FIELD


def test_rank_exceeds_bound():
    cert = certify_decomposition(_strassen(), max_rank=6)
    assert cert.reason is F.RANK_EXCEEDS_BOUND


def test_malformed_inputs_never_raise():
    assert certify_decomposition("nope").reason is F.MALFORMED_RECORD  # type: ignore[arg-type]
    assert certify_decomposition(_with(_strassen(), u="rows")).reason is F.MALFORMED_RECORD
    assert certify_decomposition(_with(_strassen(), claimed_rank="7")).reason is F.MALFORMED_RECORD
    assert certify_decomposition(_with(_strassen(), claimed_rank=0)).reason is F.MALFORMED_RECORD
    u = _deep(_strassen().u)
    u[0][0] = "9" * (mc.MAX_COEFFICIENT_DIGITS + 1)
    assert certify_decomposition(_with(_strassen(), u=u)).reason is F.NON_EXACT_COEFFICIENT
    u[0][0] = 10 ** (mc.MAX_COEFFICIENT_DIGITS + 1)
    assert certify_decomposition(_with(_strassen(), u=u)).reason is F.MALFORMED_RECORD
    u[0][0] = "1/0"
    assert certify_decomposition(_with(_strassen(), u=u)).reason is F.NON_EXACT_COEFFICIENT
    bad_terms = MatrixDecomposition.from_terms([[1, 2]], n=2, m=2, p=2, field="Z")
    assert certify_decomposition(bad_terms).reason is F.MALFORMED_RECORD


def test_record_validation():
    record = _strassen().to_record()
    assert certify_record(record).certified
    assert certify_record([]).reason is F.MALFORMED_RECORD
    assert certify_record({**record, "schema": "x"}).reason is F.MALFORMED_RECORD
    assert certify_record({**record, "extra": 1}).reason is F.MALFORMED_RECORD
    missing = dict(record)
    del missing["w"]
    assert certify_record(missing).reason is F.MALFORMED_RECORD


def test_stored_certificate_is_re_derived():
    record = _strassen().to_record()
    certificate = certify_record(record).to_record()
    assert verify_certificate_record(certificate, record, max_rank=7).certified
    for key, value in (
        ("claimed_rank", 6),
        ("decomposition_sha256", "sha256:" + "0" * 64),
        ("field", "Q"),
        ("bonus", True),
    ):
        tampered = {**certificate, key: value}
        assert (
            verify_certificate_record(tampered, record).reason is F.CERTIFICATE_MISMATCH
        ), key
    assert verify_certificate_record("x", record).reason is F.CERTIFICATE_MISMATCH
    # A certificate claiming success for a broken scheme reports the fresh failure.
    broken = dict(record)
    broken["w"] = _deep(record["w"])
    broken["w"][0][0] = 0
    assert verify_certificate_record(certificate, broken).reason is F.RECONSTRUCTION_MISMATCH


def test_digest_is_representation_independent():
    s = _strassen("Q")
    as_strings = _with(s, u=[[str(x) for x in row] for row in s.u])
    assert (
        certify_decomposition(s).decomposition_sha256
        == certify_decomposition(as_strings).decomposition_sha256
    )
