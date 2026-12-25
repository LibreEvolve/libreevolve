"""Exact verifier for 4x4 complex matrix-multiplication schemes (target rank 48).

Problem (AlphaEvolve, arXiv:2506.13131, section 3.1): find a bilinear
algorithm that multiplies two 4x4 complex matrices with as few scalar
multiplications as possible, that is, a low-rank decomposition of the
``<4, 4, 4>`` matrix-multiplication tensor over the complex numbers. The
standard algorithm uses 64 multiplications; applying Strassen's 2x2 scheme
recursively uses 49; AlphaEvolve reports 48 with complex coefficients.

The candidate defines ``solve(n=4)`` and returns a dict::

    {"multiplications": R, "terms": [[u, v, w], ...]}

with exactly ``R`` terms. ``u``, ``v`` and ``w`` are lists of 16 coefficients
over the row-major entries ``(x11, x12, ..., x44)``. Term ``r`` computes one
scalar multiplication ``m_r = (u_r . vec(A)) * (v_r . vec(B))`` and adds
``w_r[k] * m_r`` to entry ``k`` of ``vec(C)``. The declared
``multiplications`` must equal the number of terms; it is checked, never
trusted.

Coefficients are exact Gaussian rationals. A real coefficient is a Python
``int``, an exact ``fractions.Fraction`` or a string ``"p"`` / ``"p/q"``; a
complex coefficient is a two-item list ``[re, im]`` of such reals. Floats,
bools, Python ``complex`` values and every subclass are refused, so nothing
can pass by rounding. Internally every coefficient is scaled by the common
denominator of the whole scheme and all arithmetic is on Gaussian integers
(pairs of Python ints).

Two exact checks, in this order:

1. the scheme is run on deterministic public Gaussian-integer probe matrices
   and compared entry by entry with the standard product (this localizes an
   error to an output entry);
2. the 16x16x16 tensor ``sum_r u_r (x) v_r (x) w_r`` is rebuilt and compared
   entry by entry with the matrix-multiplication tensor. This is the
   authoritative check: equality of tensors means the scheme computes
   ``A @ B`` for every pair of complex 4x4 matrices.

The number of scalar multiplications is the number of terms; a term with an
all-zero factor is rejected (``zero_factor``) so the count is never padded.
The score is ``inverse_rank = 1 / R``. ``meets_target`` is true only for a
scheme that passed both exact checks with ``R <= 48``; ``scheme_sha256`` is
the digest of the canonical exact scheme, so such a claim can be re-checked.

Entry points:

* ``evaluate(code)``: the cascade validator, run by the engine in its local
  validator subprocess under the evaluator timeout.
* ``reference_cases(root)`` / ``reference_score(root, cases, outputs)``: the
  #585/#603 reference-bundle protocol (``libreevolve.core.reference_verifier``).
  This file needs nothing else in the bundle.

Honesty boundary: this module is stdlib-only so it can run under
``python -I -B`` from a reference bundle. It checks supplied schemes and
never constructs one; it ships no 48-multiplication scheme. A valid scheme
proves an upper bound on the rank over the Gaussian rationals and nothing
else. Direct ``evaluate`` calls execute candidate code in the caller's
process; neither path is a security sandbox. There are no held-out cases.
"""

from __future__ import annotations

from enum import Enum
from fractions import Fraction
import hashlib
import json
import math
import re

MATRIX_SIZE = 4
ENTRIES = MATRIX_SIZE * MATRIX_SIZE
NAIVE_RANK = MATRIX_SIZE**3
"""The standard algorithm: one multiplication per (row, inner, col) triple."""
STRASSEN_SQUARED_RANK = 49
"""Strassen's 2x2 scheme applied to 2x2 blocks of 2x2 blocks."""
TARGET_RANK = 48
"""AlphaEvolve's reported rank over the complex numbers (cited, not shipped)."""
MAX_TERMS = NAIVE_RANK
MAX_COEFFICIENT_ABS = Fraction(16)
MAX_DENOMINATOR = 16
MAX_COEFFICIENT_TEXT = 16
VERIFIER_SCHEMA = "libreevolve.examples.matrix_4x4_complex.verdict.v1"

_RATIONAL_TEXT = re.compile(r"-?[0-9]{1,6}(?:/[0-9]{1,6})?")


class Rejection(str, Enum):
    """Typed reasons a candidate scheme is rejected."""

    CANDIDATE_LOAD_FAILED = "candidate_load_failed"
    MISSING_SOLVE = "missing_solve"
    CANDIDATE_RAISED = "candidate_raised"
    MALFORMED_OUTPUT = "malformed_output"
    MULTIPLICATION_COUNT_MISMATCH = "multiplication_count_mismatch"
    TERM_COUNT_OUT_OF_RANGE = "term_count_out_of_range"
    WRONG_FACTOR_LENGTH = "wrong_factor_length"
    NON_EXACT_COEFFICIENT = "non_exact_coefficient"
    COEFFICIENT_OUT_OF_RANGE = "coefficient_out_of_range"
    ZERO_FACTOR = "zero_factor"
    PRODUCT_MISMATCH = "product_mismatch"
    TENSOR_MISMATCH = "tensor_mismatch"


Gaussian = tuple[Fraction, Fraction]
"""An exact Gaussian rational ``re + im*i``."""
Factor = tuple[Gaussian, ...]
Term = tuple[Factor, Factor, Factor]
GaussInt = tuple[int, int]
Matrix = tuple[GaussInt, ...]


class _Rejected(Exception):
    def __init__(self, reason: Rejection, detail: str) -> None:
        super().__init__(detail)
        self.reason = reason
        self.detail = detail


def _real(value: object, label: str) -> Fraction:
    # Exact types only; subclasses (bool, int or Fraction subclasses) are
    # refused so nothing can override arithmetic or comparison.
    if type(value) is int:
        exact = Fraction(value)
    elif type(value) is Fraction:
        exact = Fraction(value.numerator, value.denominator)
    elif type(value) is str:
        if len(value) > MAX_COEFFICIENT_TEXT or _RATIONAL_TEXT.fullmatch(value) is None:
            raise _Rejected(
                Rejection.NON_EXACT_COEFFICIENT, f"{label} is not an integer or 'p/q' string"
            )
        numerator, _, denominator = value.partition("/")
        if denominator and int(denominator) == 0:
            raise _Rejected(Rejection.NON_EXACT_COEFFICIENT, f"{label} has a zero denominator")
        exact = Fraction(int(numerator), int(denominator) if denominator else 1)
    else:
        raise _Rejected(
            Rejection.NON_EXACT_COEFFICIENT,
            f"{label} must be an int, Fraction or 'p/q' string, got {type(value).__name__}",
        )
    if abs(exact) > MAX_COEFFICIENT_ABS or exact.denominator > MAX_DENOMINATOR:
        raise _Rejected(Rejection.COEFFICIENT_OUT_OF_RANGE, f"{label} = {exact} exceeds the cap")
    return exact


def _coefficient(value: object, label: str) -> Gaussian:
    if type(value) in (list, tuple):
        parts = tuple(value)  # type: ignore[arg-type]
        if len(parts) != 2:
            raise _Rejected(
                Rejection.MALFORMED_OUTPUT, f"{label} must be a real or a [re, im] pair"
            )
        return (_real(parts[0], label + ".re"), _real(parts[1], label + ".im"))
    return (_real(value, label), Fraction(0))


def _is_zero(factor: Factor) -> bool:
    return all(re == 0 and im == 0 for re, im in factor)


def parse_scheme(raw: object) -> tuple[Term, ...]:
    """Snapshot ``raw`` into exact immutable terms or raise ``_Rejected``."""
    if type(raw) is not dict:
        raise _Rejected(
            Rejection.MALFORMED_OUTPUT,
            "solve() must return {'multiplications': R, 'terms': [...]}, "
            f"got {type(raw).__name__}",
        )
    snapshot = dict(raw)
    if set(snapshot) != {"multiplications", "terms"}:
        raise _Rejected(
            Rejection.MALFORMED_OUTPUT, "output keys must be exactly 'multiplications' and 'terms'"
        )
    declared = snapshot["multiplications"]
    if type(declared) is not int:
        raise _Rejected(Rejection.MALFORMED_OUTPUT, "'multiplications' must be an int")
    if type(snapshot["terms"]) not in (list, tuple):
        raise _Rejected(Rejection.MALFORMED_OUTPUT, "'terms' must be a list of [u, v, w] terms")
    items = tuple(snapshot["terms"])
    if not 1 <= len(items) <= MAX_TERMS:
        raise _Rejected(
            Rejection.TERM_COUNT_OUT_OF_RANGE, f"expected 1 to {MAX_TERMS} terms, got {len(items)}"
        )
    if declared != len(items):
        raise _Rejected(
            Rejection.MULTIPLICATION_COUNT_MISMATCH,
            f"declared {declared} multiplications but the scheme has {len(items)} terms",
        )
    shaped = []
    for index, item in enumerate(items):
        if type(item) not in (list, tuple) or len(item) != 3:
            raise _Rejected(Rejection.MALFORMED_OUTPUT, f"term {index} must be a [u, v, w] triple")
        factors = []
        for name, factor in zip("uvw", tuple(item)):
            if type(factor) not in (list, tuple):
                raise _Rejected(Rejection.MALFORMED_OUTPUT, f"term {index} {name} must be a list")
            values = tuple(factor)
            if len(values) != ENTRIES:
                raise _Rejected(
                    Rejection.WRONG_FACTOR_LENGTH,
                    f"term {index} {name} has {len(values)} coefficients, expected {ENTRIES}",
                )
            factors.append(values)
        shaped.append(factors)
    terms = []
    for index, factors in enumerate(shaped):
        exact = tuple(
            tuple(_coefficient(c, f"term {index} {name}[{k}]") for k, c in enumerate(values))
            for name, values in zip("uvw", factors)
        )
        for name, factor in zip("uvw", exact):
            if _is_zero(factor):
                raise _Rejected(
                    Rejection.ZERO_FACTOR,
                    f"term {index} {name} is all zero; it computes nothing but counts as a"
                    " multiplication",
                )
        terms.append(exact)
    return tuple(terms)  # type: ignore[return-value]


# ------------------------------------------------------- Gaussian integers


def _gmul(x: GaussInt, y: GaussInt) -> GaussInt:
    return (x[0] * y[0] - x[1] * y[1], x[0] * y[1] + x[1] * y[0])


def _scaled(terms: tuple[Term, ...]) -> tuple[int, tuple[tuple[tuple[GaussInt, ...], ...], ...]]:
    """Return ``(D, terms * D)``: every coefficient as a Gaussian integer."""
    denominator = 1
    for term in terms:
        for factor in term:
            for re, im in factor:
                denominator = math.lcm(denominator, re.denominator, im.denominator)
    scaled = tuple(
        tuple(
            tuple(
                (int(re * denominator), int(im * denominator)) for re, im in factor
            )
            for factor in term
        )
        for term in terms
    )
    return denominator, scaled


def target_entries() -> frozenset[tuple[int, int, int]]:
    """Index triples ``(a, b, c)`` where the ``<4,4,4>`` tensor equals one.

    ``a`` indexes ``A[i][j]``, ``b`` indexes ``B[j][k]`` and ``c`` indexes
    ``C[i][k]``, all row-major.
    """
    n = MATRIX_SIZE
    return frozenset(
        (i * n + j, j * n + k, i * n + k) for i in range(n) for j in range(n) for k in range(n)
    )


def probe_cases() -> tuple[tuple[Matrix, Matrix], ...]:
    """Deterministic public Gaussian-integer probe pairs ``(A, B)``."""
    cases = []
    for seed in (1, 2, 3):
        a = tuple(
            ((7 * k + 3 * seed) % 11 - 5, (5 * k + seed) % 7 - 3) for k in range(ENTRIES)
        )
        b = tuple(
            ((3 * k + 5 * seed) % 13 - 6, (11 * k + 2 * seed) % 5 - 2) for k in range(ENTRIES)
        )
        cases.append((a, b))
    return tuple(cases)


def standard_product(a: Matrix, b: Matrix) -> Matrix:
    """Row-major ``A @ B`` for row-major 4x4 Gaussian-integer matrices."""
    n = MATRIX_SIZE
    out = []
    for i in range(n):
        for k in range(n):
            re = im = 0
            for j in range(n):
                p = _gmul(a[i * n + j], b[j * n + k])
                re += p[0]
                im += p[1]
            out.append((re, im))
    return tuple(out)


def _dot(factor: tuple[GaussInt, ...], x: Matrix) -> GaussInt:
    re = im = 0
    for c, e in zip(factor, x):
        if c != (0, 0):
            p = _gmul(c, e)
            re += p[0]
            im += p[1]
    return (re, im)


def check_scheme(
    terms: tuple[Term, ...], probes: tuple[tuple[Matrix, Matrix], ...] | None = None
) -> int:
    """Return the multiplication count of a correct scheme or raise ``_Rejected``."""
    denominator, scaled = _scaled(terms)
    cube = denominator**3
    n = MATRIX_SIZE
    for index, (a, b) in enumerate(probe_cases() if probes is None else probes):
        out = [(0, 0)] * ENTRIES
        for u, v, w in scaled:
            m = _gmul(_dot(u, a), _dot(v, b))
            for k, c in enumerate(w):
                if c != (0, 0):
                    p = _gmul(c, m)
                    out[k] = (out[k][0] + p[0], out[k][1] + p[1])
        want = standard_product(a, b)
        for k in range(ENTRIES):
            if out[k] != (want[k][0] * cube, want[k][1] * cube):
                got = (Fraction(out[k][0], cube), Fraction(out[k][1], cube))
                raise _Rejected(
                    Rejection.PRODUCT_MISMATCH,
                    f"probe {index}: C[{k // n}][{k % n}] is {got[0]}+{got[1]}i,"
                    f" expected {want[k][0]}+{want[k][1]}i",
                )
    accumulated: dict[tuple[int, int, int], GaussInt] = {}
    for u, v, w in scaled:
        nu = [(i, c) for i, c in enumerate(u) if c != (0, 0)]
        nv = [(j, c) for j, c in enumerate(v) if c != (0, 0)]
        nw = [(k, c) for k, c in enumerate(w) if c != (0, 0)]
        for i, cu in nu:
            for j, cv in nv:
                uv = _gmul(cu, cv)
                for k, cw in nw:
                    p = _gmul(uv, cw)
                    old = accumulated.get((i, j, k), (0, 0))
                    accumulated[(i, j, k)] = (old[0] + p[0], old[1] + p[1])
    ones = target_entries()
    for index in sorted(set(accumulated) | ones):
        want = (cube, 0) if index in ones else (0, 0)
        got = accumulated.get(index, (0, 0))
        if got != want:
            raise _Rejected(
                Rejection.TENSOR_MISMATCH,
                f"tensor entry {index} is {Fraction(got[0], cube)}+{Fraction(got[1], cube)}i,"
                f" expected {want[0] // cube}",
            )
    return len(terms)


def canonical_scheme(terms: tuple[Term, ...]) -> list:
    """JSON-safe exact form: every coefficient as ``["re", "im"]`` strings."""
    return [
        [[[str(re), str(im)] for re, im in factor] for factor in term] for term in terms
    ]


def scheme_digest(terms: tuple[Term, ...]) -> str:
    encoded = json.dumps(canonical_scheme(terms), separators=(",", ":")).encode("ascii")
    return hashlib.sha256(encoded).hexdigest()


def verify(
    raw: object, probes: tuple[tuple[Matrix, Matrix], ...] | None = None
) -> dict:
    """Verify a candidate's output exactly; never raises."""
    try:
        terms = parse_scheme(raw)
        rank = check_scheme(terms, probes)
        digest = scheme_digest(terms)
    except _Rejected as exc:
        return _verdict(None, None, exc.reason, exc.detail)
    except Exception as exc:  # a hostile container can raise while being read
        return _verdict(None, None, Rejection.MALFORMED_OUTPUT, type(exc).__name__)
    return _verdict(rank, digest, None, None)


def _verdict(
    rank: int | None, digest: str | None, reason: Rejection | None, detail: str | None
) -> dict:
    valid = reason is None and rank is not None
    return {
        "schema": VERIFIER_SCHEMA,
        "is_valid": valid,
        "inverse_rank": 1.0 / rank if valid and rank else 0.0,
        "multiplications": rank if valid else None,
        "target_multiplications": TARGET_RANK,
        "naive_multiplications": NAIVE_RANK,
        "strassen_squared_multiplications": STRASSEN_SQUARED_RANK,
        "meets_target": bool(valid and rank is not None and rank <= TARGET_RANK),
        "scheme_sha256": digest if valid else None,
        "reason": reason.value if reason is not None else None,
        "detail": detail,
        "tensor_checked": valid,
    }


def _metrics(verdict: dict) -> dict:
    return {
        "inverse_rank": verdict["inverse_rank"],
        "is_valid": verdict["is_valid"],
        "outputs": verdict,
    }


def evaluate(code: str) -> dict:
    """Cascade entry point: run ``solve(4)`` from ``code`` and verify it."""
    namespace: dict = {"__name__": "_libreevolve_candidate"}
    try:
        exec(compile(code, "<candidate>", "exec"), namespace)  # noqa: S102
    except BaseException as exc:  # includes candidate SystemExit
        return _metrics(_verdict(None, None, Rejection.CANDIDATE_LOAD_FAILED, type(exc).__name__))
    solve = namespace.get("solve")
    if not callable(solve):
        return _metrics(_verdict(None, None, Rejection.MISSING_SOLVE, "solve is not defined"))
    try:
        raw = solve(MATRIX_SIZE)
    except BaseException as exc:
        return _metrics(_verdict(None, None, Rejection.CANDIDATE_RAISED, type(exc).__name__))
    try:
        return _metrics(verify(raw))
    except BaseException as exc:
        return _metrics(_verdict(None, None, Rejection.MALFORMED_OUTPUT, type(exc).__name__))


def reference_cases(root: str) -> list:
    """Reference-bundle phase 1: the single case is the matrix size."""
    del root
    return [MATRIX_SIZE]


def reference_score(root: str, cases: list, outputs: list) -> dict:
    """Reference-bundle phase 2: verify the candidate's JSON output."""
    del root
    if cases != [MATRIX_SIZE] or type(outputs) is not list or len(outputs) != 1:
        verdict = _verdict(
            None, None, Rejection.MALFORMED_OUTPUT, "expected one output for one case"
        )
    else:
        verdict = verify(outputs[0])
    return {
        "is_valid": verdict["is_valid"],
        "score": verdict["inverse_rank"],
        "multiplications": verdict["multiplications"],
        "meets_target": verdict["meets_target"],
        "reason": verdict["reason"],
    }
