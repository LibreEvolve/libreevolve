"""Tests for the independent exact tensor rank witness verifier.

Every witness here is a classical, published decomposition (the naive
algorithm, Strassen 1969, Laderman 1976 and the two-level Strassen recursion)
or a deliberately corrupted copy of one. No new rank result is claimed.
"""
from __future__ import annotations

import ast
from collections.abc import Mapping
from fractions import Fraction
import json
from pathlib import Path

import pytest

from libreevolve.problems.benchmarks import tensor_rank_witness as trw
from libreevolve.problems.benchmarks.tensor_rank_witness import (
    MAX_DIMENSION,
    TensorRankWitness,
    matrix_multiplication_tensor,
    verify_witness,
    verify_witness_record,
)


def _vec(width: int, entries: dict[int, object]) -> list[object]:
    row: list[object] = [0] * width
    for index, value in entries.items():
        row[index] = value
    return row


def naive_witness(n: int, m: int, p: int) -> TensorRankWitness:
    """The schoolbook algorithm: one product per (i, j, k), rank n*m*p."""

    u, v, w = [], [], []
    for i in range(n):
        for j in range(m):
            for k in range(p):
                u.append(_vec(n * m, {i * m + j: 1}))
                v.append(_vec(m * p, {j * p + k: 1}))
                w.append(_vec(n * p, {i * p + k: 1}))
    return TensorRankWitness.from_factors(n, m, p, u, v, w)


# A, B and C entries of a 2x2 product, flattened row-major.
A11, A12, A21, A22 = range(4)
B11, B12, B21, B22 = range(4)
C11, C12, C21, C22 = range(4)

STRASSEN_U = [
    _vec(4, {A11: 1, A22: 1}),
    _vec(4, {A21: 1, A22: 1}),
    _vec(4, {A11: 1}),
    _vec(4, {A22: 1}),
    _vec(4, {A11: 1, A12: 1}),
    _vec(4, {A21: 1, A11: -1}),
    _vec(4, {A12: 1, A22: -1}),
]
STRASSEN_V = [
    _vec(4, {B11: 1, B22: 1}),
    _vec(4, {B11: 1}),
    _vec(4, {B12: 1, B22: -1}),
    _vec(4, {B21: 1, B11: -1}),
    _vec(4, {B22: 1}),
    _vec(4, {B11: 1, B12: 1}),
    _vec(4, {B21: 1, B22: 1}),
]
STRASSEN_W = [
    _vec(4, {C11: 1, C22: 1}),
    _vec(4, {C21: 1, C22: -1}),
    _vec(4, {C12: 1, C22: 1}),
    _vec(4, {C11: 1, C21: 1}),
    _vec(4, {C11: -1, C12: 1}),
    _vec(4, {C22: 1}),
    _vec(4, {C11: 1}),
]


def strassen_witness() -> TensorRankWitness:
    return TensorRankWitness.from_factors(2, 2, 2, STRASSEN_U, STRASSEN_V, STRASSEN_W)


# Laderman (1976), rank 23 for <3,3,3>: each product is (sum of A terms) *
# (sum of B terms); the third list names the C entries each product feeds.
_LADERMAN_PRODUCTS = [
    ("+11 +12 +13 -21 -22 -32 -33", "+22"),
    ("+11 -21", "-12 +22"),
    ("+22", "-11 +12 +21 -22 -23 -31 +33"),
    ("-11 +21 +22", "+11 -12 +22"),
    ("+21 +22", "-11 +12"),
    ("+11", "+11"),
    ("-11 +31 +32", "+11 -13 +23"),
    ("-11 +31", "+13 -23"),
    ("+31 +32", "-11 +13"),
    ("+11 +12 +13 -22 -23 -31 -32", "+23"),
    ("+32", "-11 +13 +21 -22 -23 -31 +32"),
    ("-13 +32 +33", "+22 +31 -32"),
    ("+13 -33", "+22 -32"),
    ("+13", "+31"),
    ("+32 +33", "-31 +32"),
    ("-13 +22 +23", "+23 +31 -33"),
    ("+13 -23", "+23 -33"),
    ("+22 +23", "-31 +33"),
    ("+12", "+21"),
    ("+23", "+32"),
    ("+21", "+13"),
    ("+31", "+12"),
    ("+33", "+33"),
]
_LADERMAN_OUTPUTS = {
    "11": [6, 14, 19],
    "12": [1, 4, 5, 6, 12, 14, 15],
    "13": [6, 7, 9, 10, 14, 16, 18],
    "21": [2, 3, 4, 6, 14, 16, 17],
    "22": [2, 4, 5, 6, 20],
    "23": [14, 16, 17, 18, 21],
    "31": [6, 7, 8, 11, 12, 13, 14],
    "32": [12, 13, 14, 15, 22],
    "33": [6, 7, 8, 9, 23],
}


def _parse_terms(text: str) -> list[int]:
    row = [0] * 9
    for term in text.split():
        sign = -1 if term[0] == "-" else 1
        row[(int(term[1]) - 1) * 3 + int(term[2]) - 1] = sign
    return row


def laderman_witness() -> TensorRankWitness:
    u = [_parse_terms(a) for a, _ in _LADERMAN_PRODUCTS]
    v = [_parse_terms(b) for _, b in _LADERMAN_PRODUCTS]
    w = [[0] * 9 for _ in _LADERMAN_PRODUCTS]
    for entry, products in _LADERMAN_OUTPUTS.items():
        for product in products:
            w[product - 1][(int(entry[0]) - 1) * 3 + int(entry[1]) - 1] = 1
    return TensorRankWitness.from_factors(3, 3, 3, u, v, w)


def kronecker_square(base: TensorRankWitness) -> TensorRankWitness:
    """Two-level block recursion of a square witness: <s,s,s> -> <s^2,s^2,s^2>."""

    s = base.n
    big = s * s

    def index(outer: int, inner: int, cols: int) -> int:
        # outer/inner are flattened (row, col) indices of an s x s grid.
        i1, j1 = divmod(outer, s)
        i2, j2 = divmod(inner, s)
        return (i1 * s + i2) * cols + (j1 * s + j2)

    def factor(rows: tuple[tuple[object, ...], ...]) -> list[list[object]]:
        out = []
        for r1 in rows:
            for r2 in rows:
                row: list[object] = [0] * (big * big)
                for a1, x in enumerate(r1):
                    for a2, y in enumerate(r2):
                        row[index(a1, a2, big)] = x * y  # type: ignore[operator]
                out.append(row)
        return out

    return TensorRankWitness.from_factors(
        big, big, big, factor(base.u), factor(base.v), factor(base.w)
    )


def _replace(witness: TensorRankWitness, **changes: object) -> TensorRankWitness:
    data = {
        "n": witness.n,
        "m": witness.m,
        "p": witness.p,
        "rank": witness.rank,
        "u": witness.u,
        "v": witness.v,
        "w": witness.w,
    }
    data.update(changes)
    return TensorRankWitness(**data)  # type: ignore[arg-type]


def _set(rows: tuple[tuple[object, ...], ...], r: int, c: int, value: object):
    mutable = [list(row) for row in rows]
    mutable[r][c] = value
    return tuple(tuple(row) for row in mutable)


# --- target tensor ----------------------------------------------------------


def test_matrix_multiplication_tensor_support() -> None:
    support = matrix_multiplication_tensor(2, 3, 4)
    assert len(support) == 2 * 3 * 4
    assert (1 * 3 + 2, 2 * 4 + 3, 1 * 4 + 3) in support
    with pytest.raises(ValueError):
        matrix_multiplication_tensor(0, 2, 2)
    with pytest.raises(ValueError):
        matrix_multiplication_tensor(True, 2, 2)  # type: ignore[arg-type]


# --- known-correct witnesses -------------------------------------------------


@pytest.mark.parametrize("field", ["Z", "Q", "R", "C", "F2"])
def test_strassen_rank_7_verifies_in_every_field(field: str) -> None:
    result = verify_witness(strassen_witness(), field)  # type: ignore[arg-type]
    assert result.valid, result.issues
    assert result.claimed_rank == 7
    assert result.factor_count == 7
    assert result.shape == (2, 2, 2)
    assert result.mismatch_count == 0
    assert result.issues == ()


@pytest.mark.parametrize("field", ["Z", "Q", "R", "C", "F2"])
def test_laderman_rank_23_verifies(field: str) -> None:
    result = verify_witness(laderman_witness(), field)  # type: ignore[arg-type]
    assert result.valid, result.issues
    assert result.claimed_rank == 23
    assert result.shape == (3, 3, 3)


@pytest.mark.parametrize("shape", [(1, 1, 1), (2, 2, 2), (2, 3, 4), (3, 1, 2)])
def test_naive_witness_verifies_rectangular(shape: tuple[int, int, int]) -> None:
    witness = naive_witness(*shape)
    result = verify_witness(witness, "Z")
    assert result.valid, result.issues
    assert result.claimed_rank == shape[0] * shape[1] * shape[2]


def test_two_level_strassen_rank_49_for_4x4() -> None:
    witness = kronecker_square(strassen_witness())
    assert witness.rank == 49
    assert verify_witness(witness, "Z").valid
    broken = _replace(witness, rank=48, u=witness.u[:48], v=witness.v[:48], w=witness.w[:48])
    result = verify_witness(broken, "Z")
    assert not result.valid
    assert result.mismatch_count > 0


def test_complex_coefficients_verify_exactly() -> None:
    base = strassen_witness()
    # Scale u_r by i and v_r by -i: each rank-one term is unchanged.
    u = [[[0, c] for c in row] for row in base.u]
    v = [[[0, -c] for c in row] for row in base.v]  # type: ignore[operator]
    witness = TensorRankWitness.from_factors(2, 2, 2, u, v, base.w)
    assert verify_witness(witness, "C").valid
    # Real fields refuse complex entries outright.
    real = verify_witness(witness, "Q")
    assert not real.valid
    assert "complex" in real.issues[0]
    # Scaling only u by i multiplies every term by i: wrong tensor.
    only_u = TensorRankWitness.from_factors(2, 2, 2, u, base.v, base.w)
    assert not verify_witness(only_u, "C").valid


def test_rational_coefficients_verify_over_q_but_not_z() -> None:
    base = strassen_witness()
    u = [[Fraction(2) * c for c in row] for row in base.u]
    v = [[Fraction(c, 2) for c in row] for row in base.v]  # type: ignore[arg-type]
    witness = TensorRankWitness.from_factors(2, 2, 2, u, v, base.w)
    assert verify_witness(witness, "Q").valid
    assert verify_witness(witness, "R").valid
    over_z = verify_witness(witness, "Z")
    assert not over_z.valid
    assert "integers" in over_z.issues[0]


def test_f2_reduction_accepts_witness_that_fails_over_z() -> None:
    witness = naive_witness(2, 2, 2)
    tweaked = _replace(witness, u=_set(witness.u, 0, 0, 3))
    assert verify_witness(tweaked, "F2").valid
    over_z = verify_witness(tweaked, "Z")
    assert not over_z.valid
    assert over_z.mismatch_count == 1


# --- tampered witnesses fail closed -------------------------------------------


def test_claimed_rank_below_factor_count_fails_closed() -> None:
    result = verify_witness(_replace(strassen_witness(), rank=6), "Z")
    assert not result.valid
    assert result.claimed_rank == 6
    assert "claimed rank is 6" in result.issues[0]


def test_claimed_rank_above_factor_count_fails_closed() -> None:
    result = verify_witness(_replace(strassen_witness(), rank=8), "Q")
    assert not result.valid
    assert "claimed rank is 8" in result.issues[0]


def test_dropped_factor_fails() -> None:
    base = strassen_witness()
    dropped = _replace(base, rank=6, u=base.u[1:], v=base.v[1:], w=base.w[1:])
    result = verify_witness(dropped, "Z")
    assert not result.valid
    assert result.mismatch_count > 0
    assert result.first_mismatch is not None


def test_unequal_factor_lengths_fail() -> None:
    base = strassen_witness()
    result = verify_witness(_replace(base, w=base.w[:6]), "Z")
    assert not result.valid
    assert result.factor_count is None


@pytest.mark.parametrize("factor", ["u", "v", "w"])
@pytest.mark.parametrize("field", ["Z", "C", "F2"])
def test_single_coefficient_flip_fails(factor: str, field: str) -> None:
    base = laderman_witness()
    rows = getattr(base, factor)
    original = rows[5][0]
    tampered = _replace(base, **{factor: _set(rows, 5, 0, 1 - original)})
    result = verify_witness(tampered, field)  # type: ignore[arg-type]
    assert not result.valid
    assert result.mismatch_count > 0


def test_sign_flip_detected_over_z_but_invisible_over_f2() -> None:
    base = strassen_witness()
    tampered = _replace(base, w=_set(base.w, 4, 0, 1))  # -C11 -> +C11
    assert not verify_witness(tampered, "Z").valid
    # -1 == +1 in F2, so the same edit is still a valid F2 witness.
    assert verify_witness(tampered, "F2").valid


@pytest.mark.parametrize(
    "bad",
    [1.0, float("nan"), float("inf"), complex(1, 0), True, None, "1e3", "0x1", "1/0", "abc", [1]],
)
def test_non_exact_or_malformed_coefficients_fail_closed(bad: object) -> None:
    base = strassen_witness()
    result = verify_witness(_replace(base, u=_set(base.u, 0, 0, bad)), "Q")
    assert not result.valid
    assert result.issues


def test_complex_pair_must_have_two_exact_parts() -> None:
    base = strassen_witness()
    for bad in ([1], [1, 2, 3], [1.0, 0], [0, "x"]):
        result = verify_witness(_replace(base, u=_set(base.u, 0, 0, bad)), "C")
        assert not result.valid


def test_wrong_row_width_fails() -> None:
    base = strassen_witness()
    rows = [list(row) for row in base.v]
    rows[2] = rows[2] + [0]
    result = verify_witness(_replace(base, v=tuple(tuple(r) for r in rows)), "Z")
    assert not result.valid
    assert "expected 4" in result.issues[0]


def test_malformed_factor_containers_return_verdict() -> None:
    class UnreadableList(list):
        def __iter__(self):
            raise AssertionError("invalid factors must be rejected before copying")

    unit = naive_witness(1, 1, 1)
    record = unit.to_record("Z")
    assert verify_witness(_replace(unit, u=[[1]]), "Z").valid
    assert verify_witness_record({**record, "u": ((1,),)}).valid

    malformed = (None, 1, {0: 1}, "1", b"\x01", bytearray(b"\x01"), memoryview(b"\x01"))
    cases = [{factor: value} for factor in ("u", "v", "w") for value in malformed]
    cases += [{factor: [value]} for factor in ("u", "v", "w") for value in malformed]
    cases += [
        {"n": MAX_DIMENSION + 1, "u": UnreadableList([[1]])},
        {"rank": trw.MAX_RANK + 1, "u": UnreadableList([[1]])},
        {"u": range(10**100)},
        {"u": [range(10**100)]},
        {"u": UnreadableList([[1], [1]])},
        {"u": [UnreadableList([1, 1])]},
        {"u": [[1]], "w": [[1, 0]]},
    ]
    for changes in cases:
        direct = verify_witness(_replace(unit, **changes), "Z")
        recorded = verify_witness_record({**record, **changes})
        for result in (direct, recorded):
            assert result.valid is False, changes
            assert result.field == "Z"
            assert result.mismatch_count == 0
            assert result.first_mismatch is None
            assert result.issues


class _NoIterator(list):
    __iter__ = None


class _BrokenIterator(list):
    def __iter__(self):
        yield from super().__iter__()
        raise RuntimeError("failed while checking for extra items")


class _BrokenLength(list):
    def __len__(self):
        raise RuntimeError("length unavailable")


@pytest.mark.parametrize("container", [_NoIterator, _BrokenIterator, _BrokenLength])
@pytest.mark.parametrize("level", ["matrix", "row", "pair"])
@pytest.mark.parametrize("recorded", [False, True])
def test_unreadable_sequences_return_verdict(container, level, recorded) -> None:
    unit = naive_witness(1, 1, 1)
    factor = {
        "matrix": container([[1]]),
        "row": [container([1])],
        "pair": [[container([1, 0])]],
    }[level]
    if recorded:
        result = verify_witness_record({**unit.to_record("C"), "u": factor})
    else:
        result = verify_witness(_replace(unit, u=factor), "C")
    assert not result.valid
    assert result.mismatch_count == 0
    assert result.first_mismatch is None
    assert result.issues[0].startswith("u")


@pytest.mark.parametrize("field", ["Z", "C"])
def test_record_snapshots_each_factor_before_next_lookup(field: str) -> None:
    buffer = [[[0, 0]]] if field == "C" else [[0]]

    class SharedFactors(dict):
        def __getitem__(self, key):
            if key in ("u", "v", "w"):
                row = buffer[0][0] if field == "C" else buffer[0]
                row[0] = int(key != "u")
                return buffer
            return super().__getitem__(key)

    record = SharedFactors(naive_witness(1, 1, 1).to_record(field))
    result = verify_witness_record(record)
    assert not result.valid
    assert result.mismatch_count == 1
    assert result.first_mismatch == (0, 0, 0)


@pytest.mark.parametrize("invalid", [{"n": 0}, {"rank": 0}])
def test_record_checks_bounds_before_mapping_lookups(invalid) -> None:
    class GuardedRecord(dict):
        __contains__ = Mapping.__contains__

        def __getitem__(self, key):
            if key in ("u", "v", "w"):
                pytest.fail("read a factor before validating dimensions and rank")
            return super().__getitem__(key)

    record = GuardedRecord(naive_witness(1, 1, 1).to_record("Z"))
    record.update(invalid)
    assert not verify_witness_record(record).valid


class _MiscountedList(list):
    def __init__(self, items, reported=1):
        super().__init__(items)
        self.reported = reported

    def __len__(self):
        return self.reported

    def __iter__(self):
        yield from super().__iter__()
        if list.__len__(self) > self.reported:
            raise AssertionError("iteration continued past the first extra item")


@pytest.mark.parametrize(
    "factor",
    [
        _MiscountedList([]),
        _MiscountedList([[1], [0]]),
        [_MiscountedList([])],
        [_MiscountedList([1, 0])],
        [[_MiscountedList([1], reported=2)]],
        [[_MiscountedList([1, 0, 0], reported=2)]],
        [[_MiscountedList([1, 0], reported=10**100)]],
    ],
)
def test_inconsistent_factor_lengths_fail_before_contraction(factor: object) -> None:
    unit = naive_witness(1, 1, 1)
    direct = verify_witness(_replace(unit, u=factor), "C")
    recorded = verify_witness_record({**unit.to_record("C"), "u": factor})
    for result in (direct, recorded):
        assert not result.valid
        assert result.mismatch_count == 0
        assert result.first_mismatch is None
        assert result.issues


@pytest.mark.parametrize("factor", ["u", "v", "w"])
@pytest.mark.parametrize("field", ["Z", "C"])
def test_reused_row_buffers_preserve_yielded_coefficients(factor: str, field: str) -> None:
    class ReusedRows(list):
        def __iter__(self):
            row = [0]
            yield row
            row[0] = 1
            yield row

    factors = {name: [[1], [1]] for name in ("u", "v", "w")}
    factors[factor] = ReusedRows([None, None])
    factors[next(name for name in factors if name != factor)] = [[1], [0]]
    unit = _replace(naive_witness(1, 1, 1), rank=2, **factors)
    record = {**naive_witness(1, 1, 1).to_record(field), "rank": 2, **factors}
    for result in (verify_witness(unit, field), verify_witness_record(record)):
        assert not result.valid
        assert result.mismatch_count == 1


def test_reused_complex_coefficient_buffer_preserves_yielded_values() -> None:
    class ReusedCoefficients(list):
        def __iter__(self):
            pair = [0, 0]
            yield pair
            pair[0] = 1
            yield pair

    # The first u coefficient is zero; the second is multiplied by zero.
    factors = {"u": [ReusedCoefficients([None, None])], "v": [[1, 0]], "w": [[1]]}
    unit = _replace(naive_witness(1, 2, 1), rank=1, **factors)
    record = {**naive_witness(1, 2, 1).to_record("C"), "rank": 1, **factors}
    for result in (verify_witness(unit, "C"), verify_witness_record(record)):
        assert not result.valid
        assert result.first_mismatch == (0, 0, 0)


@pytest.mark.parametrize(
    "changes",
    [
        {"n": 0},
        {"m": MAX_DIMENSION + 1},
        {"p": 2.0},
        {"n": True},
        {"rank": 0},
        {"rank": "7"},
        {"rank": trw.MAX_RANK + 1},
    ],
)
def test_bad_shape_or_rank_fails_closed(changes: dict[str, object]) -> None:
    result = verify_witness(_replace(strassen_witness(), **changes), "Z")
    assert not result.valid
    assert result.issues


def test_unknown_field_fails_closed() -> None:
    result = verify_witness(strassen_witness(), "F3")  # type: ignore[arg-type]
    assert not result.valid
    assert "field" in result.issues[0]


def test_all_zero_witness_fails() -> None:
    zeros = [[0] * 4 for _ in range(7)]
    witness = TensorRankWitness.from_factors(2, 2, 2, zeros, zeros, zeros)
    result = verify_witness(witness, "Z")
    assert not result.valid
    assert result.mismatch_count == 8


# --- JSON records -------------------------------------------------------------


def test_record_round_trip_through_json() -> None:
    base = strassen_witness()
    u = [[Fraction(2) * c for c in row] for row in base.u]
    v = [[Fraction(c, 2) for c in row] for row in base.v]  # type: ignore[arg-type]
    witness = TensorRankWitness.from_factors(2, 2, 2, u, v, base.w)
    record = json.loads(json.dumps(witness.to_record(field="Q")))
    assert record["v"][0][0] == "1/2"
    result = verify_witness_record(record)
    assert result.valid, result.issues
    summary = json.loads(json.dumps(result.to_record()))
    assert summary["valid"] is True
    assert summary["claimed_rank"] == 7
    assert summary["shape"] == [2, 2, 2]


def test_record_complex_round_trip() -> None:
    base = strassen_witness()
    u = [[[0, c] for c in row] for row in base.u]
    v = [[[0, -c] for c in row] for row in base.v]  # type: ignore[operator]
    record = json.loads(
        json.dumps(TensorRankWitness.from_factors(2, 2, 2, u, v, base.w).to_record("C"))
    )
    assert verify_witness_record(record).valid


def test_record_rank_tamper_fails_closed() -> None:
    record = strassen_witness().to_record(field="Z")
    record["rank"] = 6
    result = verify_witness_record(record)
    assert not result.valid
    summary = result.to_record()
    assert summary["valid"] is False
    assert summary["issues"]


def test_witness_version_requires_exact_integer() -> None:
    record = laderman_witness().to_record("Z")
    assert verify_witness_record(record).valid
    for version in (True, 1.0, Fraction(1), "1", None):
        result = verify_witness_record({**record, "version": version})
        assert result.valid is False, version
        assert result.shape is None
        assert result.claimed_rank is None
        assert result.factor_count is None
        assert result.mismatch_count == 0
        assert result.first_mismatch is None
        assert "version" in result.issues[0]


@pytest.mark.parametrize(
    "mutate, message",
    [
        (lambda r: r.update(schema="other"), "schema"),
        (lambda r: r.update(version=2), "version"),
        (lambda r: r.update(extra=1), "unknown keys"),
        (lambda r: r.pop("w"), "missing"),
        (lambda r: r.update(field="F7"), "field must be"),
        (lambda r: r.update(u="not rows"), "u must be a list of rows"),
        (lambda r: r.update(v=[1] * r["rank"]), "v[0] must be a list of coefficients"),
    ],
)
def test_record_structure_errors_fail_closed(mutate, message: str) -> None:
    record = strassen_witness().to_record(field="Z")
    mutate(record)
    result = verify_witness_record(record)
    assert not result.valid
    assert message in result.issues[0]


def test_record_field_resolution() -> None:
    record = strassen_witness().to_record()
    assert not verify_witness_record(record).valid  # no field anywhere
    assert verify_witness_record(record, field="F2").valid
    record["field"] = "Z"
    mismatch = verify_witness_record(record, field="Q")
    assert not mismatch.valid
    assert "differs" in mismatch.issues[0]
    assert not verify_witness_record(["not", "a", "mapping"]).valid


# --- independence ---------------------------------------------------------------


def test_verifier_imports_no_search_code() -> None:
    source = Path(trw.__file__).read_text(encoding="utf-8")
    tree = ast.parse(source)
    imported: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported.update(alias.name.split(".")[0] for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            imported.add(node.module.split(".")[0])
    assert imported <= {"__future__", "dataclasses", "fractions", "re", "typing"}
    assert "float(" not in source
    assert "isclose" not in source
