"""Exact certification of claimed matrix multiplication schemes.

A *scheme* (a bilinear algorithm, or a rank decomposition of the matrix
multiplication tensor ``<n, m, p>``) is three factor matrices ``u``
(``R x n*m``), ``v`` (``R x m*p``) and ``w`` (``R x n*p``). Term ``r``
computes ``m_r = (u_r . vec(A)) * (v_r . vec(B))`` and adds ``w_r[c] * m_r``
to entry ``c`` of ``vec(C)``; every ``vec`` is row-major. The scheme is
correct exactly when ``sum_r u_r (x) v_r (x) w_r`` equals the tensor ``T`` with
``T[i*m+j, j*p+k, i*p+k] = 1`` and zeros elsewhere. This is the layout used by
:mod:`libreevolve.problems.benchmarks.tensor_rank_witness` and by the bundled
``matrix_multiplication`` problem (``w`` indexes ``C[i, k]``, not transposed).

:func:`certify_decomposition` rebuilds that tensor in exact arithmetic over the
declared field and compares every entry with the target. There is no tolerance
anywhere: a claimed rank is certified only if the reconstruction is exact.

Declared fields:

``"Z"``
    Integers.
``"Q"``
    Rationals (``int``, :class:`fractions.Fraction` or ``"p/q"`` strings).
``"C"``
    Gaussian rationals ``Q(i)``, written ``[re, im]`` with rational parts; a
    bare rational means ``im = 0``. Schemes that need other algebraic numbers
    cannot be expressed and are out of scope.
``"F<p>"``
    The prime field of order ``p`` (for example ``"F2"`` or ``"F3"``).
    Rationals whose denominator is invertible modulo ``p`` are reduced.

Every failure carries one :class:`CertificationFailure` code. Python floats,
``complex`` values and booleans are refused as ``non_exact_coefficient`` (so a
float-only near-solution can never pass by rounding); a rational that the
field cannot hold is ``coefficient_outside_field``.

Honesty boundary: this module only checks a supplied scheme. It performs no
search and imports no sampling or LLM code. A certificate proves the upper
bound ``rank(<n, m, p>) <= R`` over the declared field and nothing more. It is
not a lower-bound proof, and on its own it is not evidence of a new or
published result. A stored certificate is never trusted:
:func:`verify_certificate_record` re-derives it from the scheme.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
from fractions import Fraction
import hashlib
import json
import re
from typing import Any, Mapping, Sequence, Union

__all__ = [
    "CERTIFICATE_SCHEMA",
    "DECOMPOSITION_SCHEMA",
    "MAX_DIMENSION",
    "MAX_PRIME",
    "MAX_RANK",
    "CertificationError",
    "CertificationFailure",
    "MatrixCertificate",
    "MatrixDecomposition",
    "ParsedDecomposition",
    "apply_scheme",
    "certify_decomposition",
    "certify_record",
    "decomposition_from_record",
    "naive_decomposition",
    "parse_decomposition",
    "parse_field",
    "reconstruction_mismatches",
    "scalar_equals_int",
    "verify_certificate_record",
]

DECOMPOSITION_SCHEMA = "libreevolve.matrix_decomposition.v1"
CERTIFICATE_SCHEMA = "libreevolve.matrix_certificate.v1"
MAX_DIMENSION = 16
MAX_RANK = 4096
MAX_PRIME = (1 << 31) - 1
MAX_COEFFICIENT_DIGITS = 64

_RATIONAL_RE = re.compile(
    r"[+-]?\d{1,%d}(?:/\d{1,%d})?" % (MAX_COEFFICIENT_DIGITS, MAX_COEFFICIENT_DIGITS)
)
_PRIME_FIELD_RE = re.compile(r"F([1-9]\d{0,9})")

_Gaussian = tuple[Fraction, Fraction]
Scalar = Union[Fraction, _Gaussian, int]
Index = tuple[int, int, int]


class CertificationFailure(str, Enum):
    """Typed reasons a claimed scheme is not certified."""

    MALFORMED_RECORD = "malformed_record"
    UNSUPPORTED_FIELD = "unsupported_field"
    SHAPE_MISMATCH = "shape_mismatch"
    FACTOR_COUNT_MISMATCH = "factor_count_mismatch"
    CLAIMED_RANK_BELOW_FACTORS = "claimed_rank_below_factors"
    RANK_EXCEEDS_BOUND = "rank_exceeds_bound"
    NON_EXACT_COEFFICIENT = "non_exact_coefficient"
    COEFFICIENT_OUTSIDE_FIELD = "coefficient_outside_field"
    RECONSTRUCTION_MISMATCH = "reconstruction_mismatch"
    CERTIFICATE_MISMATCH = "certificate_mismatch"


class CertificationError(ValueError):
    """Raised by :func:`parse_decomposition`; carries a typed reason."""

    def __init__(self, reason: CertificationFailure, detail: str) -> None:
        super().__init__(f"{reason.value}: {detail}")
        self.reason = reason
        self.detail = detail


# --- fields -------------------------------------------------------------------


@dataclass(frozen=True)
class _Field:
    name: str
    kind: str  # "Z", "Q", "C" or "F"
    prime: int = 0

    def zero(self) -> Scalar:
        if self.kind == "C":
            return (Fraction(0), Fraction(0))
        if self.kind == "F":
            return 0
        return Fraction(0)

    def one(self) -> Scalar:
        if self.kind == "C":
            return (Fraction(1), Fraction(0))
        if self.kind == "F":
            return 1
        return Fraction(1)

    def is_zero(self, x: Scalar) -> bool:
        if self.kind == "C":
            assert isinstance(x, tuple)
            return x[0] == 0 and x[1] == 0
        return x == 0

    def add(self, x: Scalar, y: Scalar) -> Scalar:
        if self.kind == "C":
            assert isinstance(x, tuple) and isinstance(y, tuple)
            return (x[0] + y[0], x[1] + y[1])
        if self.kind == "F":
            assert isinstance(x, int) and isinstance(y, int)
            return (x + y) % self.prime
        assert isinstance(x, Fraction) and isinstance(y, Fraction)
        return x + y

    def mul(self, x: Scalar, y: Scalar) -> Scalar:
        if self.kind == "C":
            assert isinstance(x, tuple) and isinstance(y, tuple)
            return (x[0] * y[0] - x[1] * y[1], x[0] * y[1] + x[1] * y[0])
        if self.kind == "F":
            assert isinstance(x, int) and isinstance(y, int)
            return (x * y) % self.prime
        assert isinstance(x, Fraction) and isinstance(y, Fraction)
        return x * y

    def embed_int(self, value: int) -> Scalar:
        if self.kind == "C":
            return (Fraction(value), Fraction(0))
        if self.kind == "F":
            return value % self.prime
        return Fraction(value)

    def to_json(self, x: Scalar) -> Any:
        if self.kind == "C":
            assert isinstance(x, tuple)
            return [_fraction_json(x[0]), _fraction_json(x[1])]
        if self.kind == "F":
            return x
        assert isinstance(x, Fraction)
        return _fraction_json(x)


def _is_prime(value: int) -> bool:
    if value < 2:
        return False
    if value % 2 == 0:
        return value == 2
    divisor = 3
    while divisor * divisor <= value:
        if value % divisor == 0:
            return False
        divisor += 2
    return True


def parse_field(name: object) -> _Field:
    """Return the declared field or raise ``unsupported_field``."""

    if type(name) is not str:
        raise CertificationError(
            CertificationFailure.UNSUPPORTED_FIELD, "field must be a string"
        )
    if name in ("Z", "Q", "C"):
        return _Field(name=name, kind=name)
    match = _PRIME_FIELD_RE.fullmatch(name)
    if match is not None:
        prime = int(match.group(1))
        if prime <= MAX_PRIME and _is_prime(prime):
            return _Field(name=name, kind="F", prime=prime)
    raise CertificationError(
        CertificationFailure.UNSUPPORTED_FIELD,
        f"field {name!r} is not Z, Q, C or F<p> for a prime p <= {MAX_PRIME}",
    )


def _fraction_json(value: Fraction) -> Any:
    return value.numerator if value.denominator == 1 else str(value)


def _rational(value: object, where: str) -> Fraction:
    # Exact types only; subclasses are refused so nothing can override arithmetic.
    if type(value) is int:
        if len(str(abs(value))) > MAX_COEFFICIENT_DIGITS:
            raise CertificationError(
                CertificationFailure.MALFORMED_RECORD, f"{where} has too many digits"
            )
        return Fraction(value)
    if type(value) is Fraction:
        if max(len(str(abs(value.numerator))), len(str(value.denominator))) > (
            MAX_COEFFICIENT_DIGITS
        ):
            raise CertificationError(
                CertificationFailure.MALFORMED_RECORD, f"{where} has too many digits"
            )
        return Fraction(value.numerator, value.denominator)
    if type(value) is str:
        text = value.strip()
        if _RATIONAL_RE.fullmatch(text) is None:
            raise CertificationError(
                CertificationFailure.NON_EXACT_COEFFICIENT,
                f"{where} = {value[:32]!r} is not an integer or 'p/q' string",
            )
        numerator, _, denominator = text.partition("/")
        if denominator and int(denominator) == 0:
            raise CertificationError(
                CertificationFailure.NON_EXACT_COEFFICIENT, f"{where} has a zero denominator"
            )
        return Fraction(int(numerator), int(denominator) if denominator else 1)
    raise CertificationError(
        CertificationFailure.NON_EXACT_COEFFICIENT,
        f"{where} must be an int, Fraction or 'p/q' string, got {type(value).__name__}",
    )


def _scalar(value: object, field: _Field, where: str) -> Scalar:
    if field.kind == "C":
        if type(value) in (list, tuple):
            parts = tuple(value)  # type: ignore[arg-type]
            if len(parts) != 2:
                raise CertificationError(
                    CertificationFailure.MALFORMED_RECORD, f"{where} must be [re, im]"
                )
            return (_rational(parts[0], where + ".re"), _rational(parts[1], where + ".im"))
        return (_rational(value, where), Fraction(0))
    if type(value) in (list, tuple):
        raise CertificationError(
            CertificationFailure.COEFFICIENT_OUTSIDE_FIELD,
            f"{where} is a complex pair but the declared field is {field.name}",
        )
    exact = _rational(value, where)
    if field.kind == "Z" and exact.denominator != 1:
        raise CertificationError(
            CertificationFailure.COEFFICIENT_OUTSIDE_FIELD, f"{where} = {exact} is not an integer"
        )
    if field.kind == "F":
        if exact.denominator % field.prime == 0:
            raise CertificationError(
                CertificationFailure.COEFFICIENT_OUTSIDE_FIELD,
                f"{where} = {exact} has a denominator divisible by {field.prime}",
            )
        inverse = pow(exact.denominator, -1, field.prime)
        return (exact.numerator * inverse) % field.prime
    return exact


# --- schemes ------------------------------------------------------------------


@dataclass(frozen=True)
class MatrixDecomposition:
    """A claimed scheme as supplied; nothing is validated on construction."""

    n: Any
    m: Any
    p: Any
    field: Any
    claimed_rank: Any
    u: Any
    v: Any
    w: Any

    @classmethod
    def from_terms(
        cls,
        terms: Sequence[Sequence[Sequence[Any]]],
        *,
        n: int,
        m: int,
        p: int,
        field: str,
        claimed_rank: int | None = None,
    ) -> "MatrixDecomposition":
        """Build from ``[[u, v, w], ...]`` terms (the bundled problem's format).

        ``claimed_rank`` defaults to the number of terms. Malformed terms are
        kept as-is so :func:`certify_decomposition` reports them.
        """

        rows: tuple[list[Any], list[Any], list[Any]] = ([], [], [])
        malformed = type(terms) not in (list, tuple)
        if not malformed:
            for term in terms:
                if type(term) not in (list, tuple) or len(term) != 3:
                    malformed = True
                    break
                for bucket, factor in zip(rows, term):
                    bucket.append(factor)
        if malformed:
            return cls(n, m, p, field, claimed_rank, terms, None, None)
        return cls(
            n=n,
            m=m,
            p=p,
            field=field,
            claimed_rank=len(rows[0]) if claimed_rank is None else claimed_rank,
            u=rows[0],
            v=rows[1],
            w=rows[2],
        )

    def to_record(self) -> dict[str, Any]:
        """JSON-safe record; :class:`Fraction` values become ``"p/q"`` strings."""

        def encode(value: Any) -> Any:
            if type(value) is Fraction:
                return _fraction_json(value)
            if type(value) in (list, tuple):
                return [encode(item) for item in value]
            return value

        return {
            "schema": DECOMPOSITION_SCHEMA,
            "n": self.n,
            "m": self.m,
            "p": self.p,
            "field": self.field,
            "claimed_rank": self.claimed_rank,
            "u": encode(self.u),
            "v": encode(self.v),
            "w": encode(self.w),
        }


_RECORD_KEYS = frozenset(
    {"schema", "n", "m", "p", "field", "claimed_rank", "u", "v", "w"}
)


def decomposition_from_record(record: object) -> MatrixDecomposition:
    """Read a ``libreevolve.matrix_decomposition.v1`` record or raise typed."""

    if not isinstance(record, Mapping):
        raise CertificationError(
            CertificationFailure.MALFORMED_RECORD, "decomposition record must be a mapping"
        )
    if record.get("schema") != DECOMPOSITION_SCHEMA:
        raise CertificationError(
            CertificationFailure.MALFORMED_RECORD,
            f"decomposition record schema must be {DECOMPOSITION_SCHEMA!r}",
        )
    keys = set(record)
    if keys != _RECORD_KEYS:
        extra = sorted(str(k) for k in keys - _RECORD_KEYS)
        missing = sorted(_RECORD_KEYS - keys)
        raise CertificationError(
            CertificationFailure.MALFORMED_RECORD,
            f"decomposition record keys differ (missing {missing}, unknown {extra})",
        )
    return MatrixDecomposition(
        n=record["n"],
        m=record["m"],
        p=record["p"],
        field=record["field"],
        claimed_rank=record["claimed_rank"],
        u=record["u"],
        v=record["v"],
        w=record["w"],
    )


def naive_decomposition(n: int, m: int, p: int, field: str = "Z") -> MatrixDecomposition:
    """The schoolbook scheme: one product per ``(i, j, k)``, rank ``n*m*p``."""

    u: list[list[int]] = []
    v: list[list[int]] = []
    w: list[list[int]] = []
    for i in range(n):
        for j in range(m):
            for k in range(p):
                u.append([1 if a == i * m + j else 0 for a in range(n * m)])
                v.append([1 if b == j * p + k else 0 for b in range(m * p)])
                w.append([1 if c == i * p + k else 0 for c in range(n * p)])
    return MatrixDecomposition(n, m, p, field, n * m * p, u, v, w)


@dataclass(frozen=True)
class ParsedDecomposition:
    """A structurally valid scheme with exact coefficients in its field."""

    n: int
    m: int
    p: int
    field: _Field
    claimed_rank: int
    u: tuple[tuple[Scalar, ...], ...]
    v: tuple[tuple[Scalar, ...], ...]
    w: tuple[tuple[Scalar, ...], ...]

    @property
    def shape(self) -> tuple[int, int, int]:
        return (self.n, self.m, self.p)

    @property
    def effective_rank(self) -> int:
        """Terms whose three factors are all non-zero (others contribute nothing)."""

        f = self.field
        return sum(
            1
            for ur, vr, wr in zip(self.u, self.v, self.w)
            if any(not f.is_zero(x) for x in ur)
            and any(not f.is_zero(x) for x in vr)
            and any(not f.is_zero(x) for x in wr)
        )

    def canonical_json(self) -> str:
        """Canonical JSON of the normalized scheme (no floats, sorted keys)."""

        f = self.field
        payload = {
            "field": f.name,
            "shape": [self.n, self.m, self.p],
            "claimed_rank": self.claimed_rank,
            "u": [[f.to_json(x) for x in row] for row in self.u],
            "v": [[f.to_json(x) for x in row] for row in self.v],
            "w": [[f.to_json(x) for x in row] for row in self.w],
        }
        return json.dumps(payload, sort_keys=True, separators=(",", ":"))

    def sha256(self) -> str:
        """``"sha256:<hex>"`` digest of :meth:`canonical_json`."""

        return "sha256:" + hashlib.sha256(self.canonical_json().encode("utf-8")).hexdigest()


def _dimension(value: object, label: str) -> int:
    if type(value) is not int or not 1 <= value <= MAX_DIMENSION:
        raise CertificationError(
            CertificationFailure.SHAPE_MISMATCH,
            f"{label} must be an integer in [1, {MAX_DIMENSION}]",
        )
    return value


def _factor_rows(rows: object, name: str) -> tuple[Any, ...]:
    if type(rows) not in (list, tuple):
        raise CertificationError(
            CertificationFailure.MALFORMED_RECORD, f"{name} must be a list of rows"
        )
    return tuple(rows)  # type: ignore[arg-type]


def parse_decomposition(
    decomposition: MatrixDecomposition,
    *,
    expected_shape: tuple[int, int, int] | None = None,
    max_rank: int | None = None,
) -> ParsedDecomposition:
    """Snapshot ``decomposition`` into exact field values or raise typed.

    This is the cheap structural stage: field, shape, factor counts, the rank
    claim and exactness of every coefficient. It does not check correctness.
    """

    if not isinstance(decomposition, MatrixDecomposition):
        raise CertificationError(
            CertificationFailure.MALFORMED_RECORD, "expected a MatrixDecomposition"
        )
    field = parse_field(decomposition.field)
    n = _dimension(decomposition.n, "n")
    m = _dimension(decomposition.m, "m")
    p = _dimension(decomposition.p, "p")
    if expected_shape is not None and (n, m, p) != tuple(expected_shape):
        raise CertificationError(
            CertificationFailure.SHAPE_MISMATCH,
            f"scheme is for <{n},{m},{p}> but <{','.join(map(str, expected_shape))}> was expected",
        )
    claimed = decomposition.claimed_rank
    if type(claimed) is not int or not 1 <= claimed <= MAX_RANK:
        raise CertificationError(
            CertificationFailure.MALFORMED_RECORD,
            f"claimed_rank must be an integer in [1, {MAX_RANK}]",
        )
    u_rows = _factor_rows(decomposition.u, "u")
    v_rows = _factor_rows(decomposition.v, "v")
    w_rows = _factor_rows(decomposition.w, "w")
    counts = (len(u_rows), len(v_rows), len(w_rows))
    if len(set(counts)) != 1:
        raise CertificationError(
            CertificationFailure.FACTOR_COUNT_MISMATCH,
            f"u, v and w have {counts[0]}, {counts[1]} and {counts[2]} rows",
        )
    used = counts[0]
    if used > MAX_RANK:
        raise CertificationError(
            CertificationFailure.MALFORMED_RECORD, f"more than {MAX_RANK} terms"
        )
    if claimed < used:
        raise CertificationError(
            CertificationFailure.CLAIMED_RANK_BELOW_FACTORS,
            f"claimed rank {claimed} but the scheme uses {used} terms",
        )
    if claimed > used:
        raise CertificationError(
            CertificationFailure.FACTOR_COUNT_MISMATCH,
            f"claimed rank {claimed} but only {used} terms were supplied",
        )
    if max_rank is not None and claimed > max_rank:
        raise CertificationError(
            CertificationFailure.RANK_EXCEEDS_BOUND,
            f"claimed rank {claimed} exceeds the bound {max_rank}",
        )
    parsed: list[tuple[tuple[Scalar, ...], ...]] = []
    for name, rows, width in (("u", u_rows, n * m), ("v", v_rows, m * p), ("w", w_rows, n * p)):
        out: list[tuple[Scalar, ...]] = []
        for r, row in enumerate(rows):
            if type(row) not in (list, tuple):
                raise CertificationError(
                    CertificationFailure.MALFORMED_RECORD, f"{name}[{r}] must be a list"
                )
            values = tuple(row)  # type: ignore[arg-type]
            if len(values) != width:
                raise CertificationError(
                    CertificationFailure.SHAPE_MISMATCH,
                    f"{name}[{r}] has {len(values)} entries, expected {width}",
                )
            out.append(
                tuple(_scalar(x, field, f"{name}[{r}][{c}]") for c, x in enumerate(values))
            )
        parsed.append(tuple(out))
    return ParsedDecomposition(n, m, p, field, claimed, parsed[0], parsed[1], parsed[2])


def apply_scheme(
    parsed: ParsedDecomposition, a: Sequence[int], b: Sequence[int]
) -> tuple[Scalar, ...]:
    """Run the scheme on row-major integer matrices ``a`` (``n*m``), ``b`` (``m*p``)."""

    f = parsed.field
    if len(a) != parsed.n * parsed.m or len(b) != parsed.m * parsed.p:
        raise ValueError("input matrices do not match the scheme's shape")
    av = [f.embed_int(int(x)) for x in a]
    bv = [f.embed_int(int(x)) for x in b]
    out = [f.zero() for _ in range(parsed.n * parsed.p)]
    for ur, vr, wr in zip(parsed.u, parsed.v, parsed.w):
        left = f.zero()
        for coeff, x in zip(ur, av):
            left = f.add(left, f.mul(coeff, x))
        right = f.zero()
        for coeff, x in zip(vr, bv):
            right = f.add(right, f.mul(coeff, x))
        product = f.mul(left, right)
        for c, coeff in enumerate(wr):
            out[c] = f.add(out[c], f.mul(coeff, product))
    return tuple(out)


def scalar_equals_int(parsed: ParsedDecomposition, value: Scalar, target: int) -> bool:
    """Exact comparison of a field element with an integer."""

    return value == parsed.field.embed_int(target)


# --- certificates -------------------------------------------------------------


@dataclass(frozen=True)
class MatrixCertificate:
    """Outcome of one exact certification."""

    certified: bool
    reason: CertificationFailure | None
    detail: str
    field: str | None
    shape: tuple[int, int, int] | None
    claimed_rank: int | None
    effective_rank: int | None
    mismatch_count: int
    first_mismatch: Index | None
    decomposition_sha256: str | None

    def to_record(self) -> dict[str, Any]:
        return {
            "schema": CERTIFICATE_SCHEMA,
            "certified": self.certified,
            "reason": None if self.reason is None else self.reason.value,
            "detail": self.detail,
            "field": self.field,
            "shape": None if self.shape is None else list(self.shape),
            "claimed_rank": self.claimed_rank,
            "effective_rank": self.effective_rank,
            "mismatch_count": self.mismatch_count,
            "first_mismatch": None if self.first_mismatch is None else list(self.first_mismatch),
            "decomposition_sha256": self.decomposition_sha256,
            "arithmetic": "exact",
            "claim_scope": "upper_bound_rank_le_claimed_rank_over_field",
        }


def _failed(
    error: CertificationError, decomposition: object
) -> MatrixCertificate:
    claimed = getattr(decomposition, "claimed_rank", None)
    field = getattr(decomposition, "field", None)
    return MatrixCertificate(
        certified=False,
        reason=error.reason,
        detail=error.detail,
        field=field if type(field) is str else None,
        shape=None,
        claimed_rank=claimed if type(claimed) is int else None,
        effective_rank=None,
        mismatch_count=0,
        first_mismatch=None,
        decomposition_sha256=None,
    )


def reconstruction_mismatches(parsed: ParsedDecomposition) -> list[Index]:
    """Sorted tensor entries where ``sum_r u_r (x) v_r (x) w_r`` differs from ``T``."""

    f = parsed.field
    n, m, p = parsed.shape
    target = {
        (i * m + j, j * p + k, i * p + k)
        for i in range(n)
        for j in range(m)
        for k in range(p)
    }
    total: dict[Index, Scalar] = {}
    for ur, vr, wr in zip(parsed.u, parsed.v, parsed.w):
        us = [(a, x) for a, x in enumerate(ur) if not f.is_zero(x)]
        vs = [(b, x) for b, x in enumerate(vr) if not f.is_zero(x)]
        ws = [(c, x) for c, x in enumerate(wr) if not f.is_zero(x)]
        for a, ua in us:
            for b, vb in vs:
                uv = f.mul(ua, vb)
                for c, wc in ws:
                    key = (a, b, c)
                    term = f.mul(uv, wc)
                    total[key] = f.add(total[key], term) if key in total else term
    one, zero = f.one(), f.zero()
    return sorted(
        key
        for key in set(total) | target
        if total.get(key, zero) != (one if key in target else zero)
    )


def certify_decomposition(
    decomposition: MatrixDecomposition,
    *,
    expected_shape: tuple[int, int, int] | None = None,
    max_rank: int | None = None,
) -> MatrixCertificate:
    """Certify ``decomposition`` exactly; never raises on bad input.

    ``expected_shape`` pins ``(n, m, p)``; ``max_rank`` is an upper bound the
    claimed rank must not exceed (for example ``48`` for a ``<= 48`` target).
    """

    try:
        parsed = parse_decomposition(
            decomposition, expected_shape=expected_shape, max_rank=max_rank
        )
    except CertificationError as exc:
        return _failed(exc, decomposition)
    mismatches = reconstruction_mismatches(parsed)
    reason = CertificationFailure.RECONSTRUCTION_MISMATCH if mismatches else None
    detail = "exact reconstruction of <%d,%d,%d>" % parsed.shape
    if mismatches:
        a, b, c = mismatches[0]
        detail = (
            f"contracted tensor differs from <{parsed.n},{parsed.m},{parsed.p}> at "
            f"{len(mismatches)} entries; first at (u={a}, v={b}, w={c})"
        )
    return MatrixCertificate(
        certified=not mismatches,
        reason=reason,
        detail=detail,
        field=parsed.field.name,
        shape=parsed.shape,
        claimed_rank=parsed.claimed_rank,
        effective_rank=parsed.effective_rank,
        mismatch_count=len(mismatches),
        first_mismatch=mismatches[0] if mismatches else None,
        decomposition_sha256=parsed.sha256(),
    )


def certify_record(
    record: object,
    *,
    expected_shape: tuple[int, int, int] | None = None,
    max_rank: int | None = None,
) -> MatrixCertificate:
    """Certify a JSON decomposition record; never raises on bad input."""

    try:
        decomposition = decomposition_from_record(record)
    except CertificationError as exc:
        return _failed(exc, None)
    return certify_decomposition(
        decomposition, expected_shape=expected_shape, max_rank=max_rank
    )


def verify_certificate_record(
    certificate: object,
    decomposition_record: object,
    *,
    expected_shape: tuple[int, int, int] | None = None,
    max_rank: int | None = None,
) -> MatrixCertificate:
    """Re-certify ``decomposition_record`` and require ``certificate`` to match.

    The stored certificate is never trusted: a fresh exact check is the
    authority, and any disagreement (a stale digest, a changed rank or a
    certificate claiming success for a scheme that fails) is reported as
    ``certificate_mismatch``. A fresh failure is returned unchanged.
    """

    fresh = certify_record(
        decomposition_record, expected_shape=expected_shape, max_rank=max_rank
    )
    if not fresh.certified:
        return fresh
    if not isinstance(certificate, Mapping):
        return _failed(
            CertificationError(
                CertificationFailure.CERTIFICATE_MISMATCH, "certificate must be a mapping"
            ),
            None,
        )
    expected = fresh.to_record()
    differing = sorted(
        key for key in expected if certificate.get(key) != expected[key]
    )
    unknown = sorted(str(key) for key in certificate if key not in expected)
    if differing or unknown:
        return MatrixCertificate(
            certified=False,
            reason=CertificationFailure.CERTIFICATE_MISMATCH,
            detail=f"stored certificate differs in {differing + unknown}",
            field=fresh.field,
            shape=fresh.shape,
            claimed_rank=fresh.claimed_rank,
            effective_rank=fresh.effective_rank,
            mismatch_count=0,
            first_mismatch=None,
            decomposition_sha256=fresh.decomposition_sha256,
        )
    return fresh
