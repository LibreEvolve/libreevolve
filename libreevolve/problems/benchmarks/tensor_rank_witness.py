"""Independent, exact verifier for matrix multiplication tensor rank witnesses.

A rank-``R`` witness for the matrix multiplication tensor ``<n, m, p>`` is three
factor matrices ``u`` (``R x n*m``), ``v`` (``R x m*p``) and ``w``
(``R x n*p``) such that, for every pair of matrices ``A`` (``n x m``) and ``B``
(``m x p``)::

    (A @ B)[i, k] == sum_r w[r][i*p + k] * (sum_ab u[r][a] A_a) * (sum_bc v[r][b] B_b)

where ``A`` and ``B`` are flattened row-major. Equivalently, the sum of the
``R`` rank-one tensors ``u_r (x) v_r (x) w_r`` equals the tensor ``T`` with
``T[(i, j), (j, k), (i, k)] = 1`` and zeros elsewhere. This is the convention
in which Strassen's algorithm has rank 7 for ``<2, 2, 2>`` and Laderman's has
rank 23 for ``<3, 3, 3>``.

The check is exact: coefficients are parsed into integers,
:class:`fractions.Fraction` values, Gaussian rationals (pairs of fractions) or
residues modulo 2, and every entry of the contracted tensor is compared with
the target without any floating tolerance. Floats, booleans and Python
``complex`` values are rejected, so a witness can never pass by rounding.

Supported scalar fields:

``"Z"``
    Integer coefficients only.
``"Q"``
    Rational coefficients.
``"R"``
    Real coefficients restricted to exactly representable rationals; a witness
    that needs irrational reals cannot be expressed here and is out of scope.
``"C"``
    Gaussian rationals, written as ``[re, im]`` pairs (a bare real is allowed).
``"F2"``
    Integer coefficients reduced modulo 2.

Rational coefficients may be given as ``int``, :class:`fractions.Fraction` or a
string such as ``"-3/4"`` so that witnesses round-trip through JSON.
Factor matrices and their rows must be sequences, excluding strings and raw
byte buffers. A witness record requires the exact integer version ``1``.

Scope and honesty boundary: this module only *checks* a supplied witness. It
imports no search, sampling or LLM code and never constructs decompositions. A
valid witness proves the upper bound ``rank <= R`` over the stated field and
nothing else; it is not a lower-bound proof and is not evidence of a new
result. Any malformed, inconsistent or oversized input fails closed with
``valid=False`` and a list of issues instead of raising.
"""
from __future__ import annotations

from dataclasses import dataclass
from fractions import Fraction
import re
from typing import Any, Callable, Iterator, Literal, Mapping, Sequence, Union

Field = Literal["Z", "Q", "R", "C", "F2"]
FIELDS: tuple[Field, ...] = ("Z", "Q", "R", "C", "F2")
WITNESS_SCHEMA = "libreevolve.tensor_rank_witness"
WITNESS_VERSION = 1
MAX_DIMENSION = 16
MAX_RANK = 4096

_RATIONAL_RE = re.compile(r"[+-]?\d{1,64}(?:/\d{1,64})?")
_Gaussian = tuple[Fraction, Fraction]
_Scalar = Union[Fraction, _Gaussian, int]
_Index = tuple[int, int, int]


class _WitnessError(ValueError):
    """Internal: a witness could not be parsed for the requested field."""


@dataclass(frozen=True)
class WitnessVerification:
    """Outcome of verifying one witness over one field."""

    valid: bool
    field: str
    shape: tuple[int, int, int] | None
    claimed_rank: int | None
    factor_count: int | None
    mismatch_count: int
    first_mismatch: _Index | None
    issues: tuple[str, ...]

    def to_record(self) -> dict[str, Any]:
        """Return a JSON-safe summary of the verification."""

        return {
            "schema": WITNESS_SCHEMA + ".verification",
            "version": WITNESS_VERSION,
            "valid": self.valid,
            "field": self.field,
            "shape": list(self.shape) if self.shape is not None else None,
            "claimed_rank": self.claimed_rank,
            "factor_count": self.factor_count,
            "mismatch_count": self.mismatch_count,
            "first_mismatch": (
                list(self.first_mismatch) if self.first_mismatch is not None else None
            ),
            "issues": list(self.issues),
        }


@dataclass(frozen=True)
class TensorRankWitness:
    """A claimed rank decomposition of the ``<n, m, p>`` multiplication tensor.

    Coefficients are kept exactly as supplied; parsing and field checks happen
    in :func:`verify_witness`, so constructing a witness never validates it.
    """

    n: int
    m: int
    p: int
    rank: int
    u: tuple[tuple[Any, ...], ...]
    v: tuple[tuple[Any, ...], ...]
    w: tuple[tuple[Any, ...], ...]

    @classmethod
    def from_factors(
        cls,
        n: int,
        m: int,
        p: int,
        u: Sequence[Sequence[Any]],
        v: Sequence[Sequence[Any]],
        w: Sequence[Sequence[Any]],
        rank: int | None = None,
    ) -> "TensorRankWitness":
        """Build a witness; ``rank`` defaults to the number of ``u`` rows."""

        return cls(
            n=n,
            m=m,
            p=p,
            rank=len(u) if rank is None else rank,
            u=tuple(tuple(row) for row in u),
            v=tuple(tuple(row) for row in v),
            w=tuple(tuple(row) for row in w),
        )

    def to_record(self, field: Field | None = None) -> dict[str, Any]:
        """Return a JSON-safe record; fractions become ``"p/q"`` strings."""

        record: dict[str, Any] = {
            "schema": WITNESS_SCHEMA,
            "version": WITNESS_VERSION,
            "n": self.n,
            "m": self.m,
            "p": self.p,
            "rank": self.rank,
            "u": [[_coefficient_to_json(c) for c in row] for row in self.u],
            "v": [[_coefficient_to_json(c) for c in row] for row in self.v],
            "w": [[_coefficient_to_json(c) for c in row] for row in self.w],
        }
        if field is not None:
            record["field"] = field
        return record


def _coefficient_to_json(value: Any) -> Any:
    if isinstance(value, Fraction):
        return str(value) if value.denominator != 1 else value.numerator
    if isinstance(value, (list, tuple)):
        return [_coefficient_to_json(part) for part in value]
    return value


def matrix_multiplication_tensor(n: int, m: int, p: int) -> frozenset[_Index]:
    """Return the support of ``<n, m, p>``; every listed entry equals one.

    Index ``(a, b, c)`` means ``a = i*m + j`` (entry ``A[i, j]``),
    ``b = j*p + k`` (entry ``B[j, k]``) and ``c = i*p + k`` (entry ``C[i, k]``).
    """

    for label, value in (("n", n), ("m", m), ("p", p)):
        if type(value) is not int or value < 1:
            raise ValueError(f"{label} must be a positive integer")
    return frozenset(
        (i * m + j, j * p + k, i * p + k)
        for i in range(n)
        for j in range(m)
        for k in range(p)
    )


# --- exact scalar parsing -------------------------------------------------


def _parse_rational(value: object, where: str) -> Fraction:
    if isinstance(value, bool):
        raise _WitnessError(f"{where}: booleans are not coefficients")
    if isinstance(value, int):
        return Fraction(value)
    if isinstance(value, Fraction):
        return value
    if isinstance(value, str):
        text = value.strip()
        if not _RATIONAL_RE.fullmatch(text):
            raise _WitnessError(f"{where}: {value!r} is not an exact rational")
        try:
            return Fraction(text)
        except ZeroDivisionError:
            raise _WitnessError(f"{where}: {value!r} has a zero denominator") from None
    if isinstance(value, (float, complex)):
        raise _WitnessError(f"{where}: floating-point values are not exact")
    raise _WitnessError(f"{where}: unsupported coefficient type {type(value).__name__}")


def _sequence_length(items: Sequence[object], where: str) -> int:
    try:
        return len(items)
    except Exception as exc:
        raise _WitnessError(f"{where} has an invalid sequence length") from exc


def _exact_items(items: Sequence[object], expected: int, where: str) -> Iterator[object]:
    """Check iteration independently of len(), stopping at the first extra item."""
    count = 0
    try:
        for item in items:
            if count == expected:
                raise _WitnessError(f"{where} yielded more than {expected} items")
            count += 1
            yield item
    except _WitnessError:
        raise
    except Exception as exc:
        raise _WitnessError(f"{where} failed during iteration") from exc
    if count != expected:
        raise _WitnessError(f"{where} yielded {count} items, expected {expected}")


def _parse_scalar(value: object, field: Field, where: str) -> _Scalar:
    if field == "C":
        if isinstance(value, (list, tuple)):
            if _sequence_length(value, where) != 2:
                raise _WitnessError(f"{where}: complex coefficient must be [re, im]")
            real, imag = _exact_items(value, 2, where)
            return (_parse_rational(real, where), _parse_rational(imag, where))
        return (_parse_rational(value, where), Fraction(0))
    if isinstance(value, (list, tuple)):
        raise _WitnessError(f"{where}: complex coefficient is not allowed over {field}")
    rational = _parse_rational(value, where)
    if field in ("Z", "F2") and rational.denominator != 1:
        raise _WitnessError(f"{where}: {field} coefficients must be integers")
    if field == "F2":
        return rational.numerator % 2
    return rational


def _is_zero(value: _Scalar, field: Field) -> bool:
    if field == "C":
        assert isinstance(value, tuple)
        return value[0] == 0 and value[1] == 0
    return value == 0


def _mul(x: _Scalar, y: _Scalar, field: Field) -> _Scalar:
    if field == "C":
        assert isinstance(x, tuple) and isinstance(y, tuple)
        return (x[0] * y[0] - x[1] * y[1], x[0] * y[1] + x[1] * y[0])
    if field == "F2":
        assert isinstance(x, int) and isinstance(y, int)
        return (x * y) % 2
    assert isinstance(x, Fraction) and isinstance(y, Fraction)
    return x * y


def _add(x: _Scalar, y: _Scalar, field: Field) -> _Scalar:
    if field == "C":
        assert isinstance(x, tuple) and isinstance(y, tuple)
        return (x[0] + y[0], x[1] + y[1])
    if field == "F2":
        assert isinstance(x, int) and isinstance(y, int)
        return (x + y) % 2
    assert isinstance(x, Fraction) and isinstance(y, Fraction)
    return x + y


def _zero(field: Field) -> _Scalar:
    if field == "C":
        return (Fraction(0), Fraction(0))
    if field == "F2":
        return 0
    return Fraction(0)


def _one(field: Field) -> _Scalar:
    if field == "C":
        return (Fraction(1), Fraction(0))
    if field == "F2":
        return 1
    return Fraction(1)


def _equals_target(value: _Scalar, target_is_one: bool, field: Field) -> bool:
    if target_is_one:
        return value == _one(field)
    return _is_zero(value, field)


def _factor_sequence(value: object, message: str) -> Sequence[object]:
    if isinstance(value, (str, bytes, bytearray, memoryview)) or not isinstance(
        value, Sequence
    ):
        raise _WitnessError(message)
    return value


def _check_factor_rows(
    rows: Sequence[object], name: str, rank: int, width: int, field: Field
) -> list[list[object]]:
    checked: list[list[object]] = []
    for r, raw in enumerate(_exact_items(rows, rank, name)):
        row = _factor_sequence(raw, f"{name}[{r}] must be a list of coefficients")
        count = _sequence_length(row, f"{name}[{r}]")
        if count != width:
            raise _WitnessError(f"{name}[{r}] has {count} entries, expected {width}")
        snapshot: list[object] = []
        for index, value in enumerate(_exact_items(row, width, f"{name}[{r}]")):
            if field == "C" and isinstance(value, (list, tuple)):
                where = f"{name}[{r}][{index}]"
                if _sequence_length(value, where) != 2:
                    raise _WitnessError(f"{where}: complex coefficient must be [re, im]")
                value = tuple(_exact_items(value, 2, where))
            snapshot.append(value)
        checked.append(snapshot)
    return checked


def _parse_factor(
    rows: Sequence[Sequence[object]], name: str, field: Field
) -> list[list[tuple[int, _Scalar]]]:
    """Parse one factor matrix into sparse rows of ``(index, nonzero value)``."""

    parsed: list[list[tuple[int, _Scalar]]] = []
    for r, row in enumerate(rows):
        sparse: list[tuple[int, _Scalar]] = []
        for index, raw in enumerate(row):
            value = _parse_scalar(raw, field, f"{name}[{r}][{index}]")
            if not _is_zero(value, field):
                sparse.append((index, value))
        parsed.append(sparse)
    return parsed


def _positive_dimension(value: object, label: str) -> int:
    if type(value) is not int or not 1 <= value <= MAX_DIMENSION:
        raise _WitnessError(f"{label} must be an integer in [1, {MAX_DIMENSION}]")
    return value


def verify_witness(witness: TensorRankWitness, field: Field) -> WitnessVerification:
    """Verify ``witness`` exactly over ``field``; never raises on bad input."""

    return _verify_factors(
        witness.n,
        witness.m,
        witness.p,
        witness.rank,
        lambda name: getattr(witness, name),
        field,
    )


def _verify_factors(
    raw_n: object,
    raw_m: object,
    raw_p: object,
    rank: object,
    get_factor: Callable[[str], object],
    field: Field,
) -> WitnessVerification:
    shape: tuple[int, int, int] | None = None
    claimed: int | None = rank if type(rank) is int else None
    factor_count: int | None = None
    try:
        if field not in FIELDS:
            raise _WitnessError(f"field must be one of {', '.join(FIELDS)}")
        n = _positive_dimension(raw_n, "n")
        m = _positive_dimension(raw_m, "m")
        p = _positive_dimension(raw_p, "p")
        shape = (n, m, p)
        if claimed is None or not 1 <= claimed <= MAX_RANK:
            raise _WitnessError(f"rank must be an integer in [1, {MAX_RANK}]")
        names = ("u", "v", "w")
        counts: list[int] = []
        checked: list[list[list[object]]] = []
        for name, width in zip(names, (n * m, m * p, n * p)):
            # A lookup can overwrite the previous matrix's backing storage.
            rows = _factor_sequence(get_factor(name), f"{name} must be a list of rows")
            counts.append(_sequence_length(rows, name))
            # After a rank mismatch only collect counts for the verdict.
            if all(count == claimed for count in counts):
                checked.append(_check_factor_rows(rows, name, claimed, width, field))
        factor_count = counts[0] if len(set(counts)) == 1 else None
        for name, count in zip(names, counts):
            if count != claimed:
                raise _WitnessError(
                    f"{name} has {count} rows but the claimed rank is {claimed}"
                )
        u, v, w = (_parse_factor(rows, name, field) for rows, name in zip(checked, names))
    except _WitnessError as exc:
        return WitnessVerification(
            valid=False,
            field=str(field),
            shape=shape,
            claimed_rank=claimed,
            factor_count=factor_count,
            mismatch_count=0,
            first_mismatch=None,
            issues=(str(exc),),
        )

    target = matrix_multiplication_tensor(n, m, p)
    total: dict[_Index, _Scalar] = {}
    for ur, vr, wr in zip(u, v, w):
        for a, ua in ur:
            for b, vb in vr:
                uv = _mul(ua, vb, field)
                for c, wc in wr:
                    key = (a, b, c)
                    term = _mul(uv, wc, field)
                    total[key] = _add(total[key], term, field) if key in total else term

    zero = _zero(field)
    mismatches = sorted(
        key
        for key in set(total) | target
        if not _equals_target(total.get(key, zero), key in target, field)
    )
    issues: tuple[str, ...] = ()
    if mismatches:
        a, b, c = mismatches[0]
        issues = (
            f"contracted tensor differs from <{n},{m},{p}> at {len(mismatches)} "
            f"entries; first at (u={a}, v={b}, w={c})",
        )
    return WitnessVerification(
        valid=not mismatches,
        field=field,
        shape=shape,
        claimed_rank=claimed,
        factor_count=claimed,
        mismatch_count=len(mismatches),
        first_mismatch=mismatches[0] if mismatches else None,
        issues=issues,
    )


def verify_witness_record(
    record: Mapping[str, Any] | object, field: Field | None = None
) -> WitnessVerification:
    """Verify a JSON-style witness record, failing closed on any defect.

    The field comes from ``field`` or from ``record["field"]``; when both are
    given they must agree.
    """

    def fail(message: str, used_field: str = "") -> WitnessVerification:
        return WitnessVerification(
            valid=False,
            field=used_field,
            shape=None,
            claimed_rank=None,
            factor_count=None,
            mismatch_count=0,
            first_mismatch=None,
            issues=(message,),
        )

    if not isinstance(record, Mapping):
        return fail("witness record must be a mapping")
    if record.get("schema") != WITNESS_SCHEMA:
        return fail(f"witness record schema must be {WITNESS_SCHEMA!r}")
    version = record.get("version")
    if type(version) is not int or version != WITNESS_VERSION:
        return fail(f"witness record version must be {WITNESS_VERSION}")
    allowed = {"schema", "version", "n", "m", "p", "rank", "field", "u", "v", "w"}
    # Mapping.__contains__ may read values, including the factor buffers.
    keys = set(record)
    unknown = sorted(str(key) for key in keys if key not in allowed)
    if unknown:
        return fail(f"witness record has unknown keys: {', '.join(unknown)}")
    missing = sorted(key for key in ("n", "m", "p", "rank", "u", "v", "w") if key not in keys)
    if missing:
        return fail(f"witness record is missing keys: {', '.join(missing)}")
    recorded = record.get("field")
    if recorded is not None and recorded not in FIELDS:
        return fail(f"witness record field must be one of {', '.join(FIELDS)}")
    if field is not None and recorded is not None and field != recorded:
        return fail(f"requested field {field} differs from record field {recorded}", field)
    used = field if field is not None else recorded
    if used is None:
        return fail("no field given and the record does not name one")
    return _verify_factors(
        record["n"],
        record["m"],
        record["p"],
        record["rank"],
        record.__getitem__,
        used,
    )


__all__ = [
    "FIELDS",
    "MAX_DIMENSION",
    "MAX_RANK",
    "WITNESS_SCHEMA",
    "WITNESS_VERSION",
    "Field",
    "TensorRankWitness",
    "WitnessVerification",
    "matrix_multiplication_tensor",
    "verify_witness",
    "verify_witness_record",
]
