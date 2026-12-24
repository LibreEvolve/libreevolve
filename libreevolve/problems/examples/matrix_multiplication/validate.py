"""Exact, deterministic verifier for 2x2 matrix-multiplication decompositions.

Problem (AlphaEvolve, arXiv:2506.13131, tensor decomposition results): find a low-rank
decomposition of the tensor of 2x2 by 2x2 matrix multiplication. The candidate
defines ``solve(n=2)`` and returns a list of rank-one terms ``[u, v, w]``,
each factor a list of four exact coefficients. Matrix entries are indexed
row-major: ``(x11, x12, x21, x22)``. A term computes the product
``m = (u . vec(A)) * (v . vec(B))`` and adds ``w[k] * m`` to entry ``k`` of
``vec(C)``. The naive algorithm has rank 8; Strassen (1969) showed rank 7.

Two entry points share one checker:

* ``evaluate(code)`` is the normal cascade validator. The engine runs it in its
  local validator subprocess under the configured evaluator timeout; it
  executes the candidate in that process and calls ``solve(2)``.
* ``reference_cases(root)`` and ``reference_score(root, cases, outputs)`` let
  this file serve as the verifier of a hash-pinned reference bundle
  (``libreevolve.core.reference_verifier``). There the candidate runs in a
  separate ``python -I`` process and this file only sees its JSON outputs. The
  bundle must also hold ``fixtures/smoke_cases.json`` and
  ``fixtures/main_cases.json``.

Exactness: coefficients must be Python ``int`` values, exact
``fractions.Fraction`` values or strings ``"p"`` / ``"p/q"`` (the only exact
non-integer form JSON can carry). Floats are refused, so there is no float
tolerance anywhere. Every check is in rational arithmetic:

1. every fixture case ``(A, B)`` is multiplied with the candidate's bilinear
   algorithm and compared entry by entry with the naive product;
2. the 4x4x4 tensor ``sum_r u_r (x) v_r (x) w_r`` is rebuilt and compared
   entry by entry with the matrix-multiplication tensor. This is the
   authoritative check: it covers every input, not only the fixtures.

Rank and score are recomputed here. The rank is the number of terms whose
three factors are all non-zero (an all-zero factor contributes nothing); the
score is ``1 / rank``. Nothing the candidate reports about itself is read.
The input is snapshotted into immutable exact values before any check. Every
rejection carries one typed reason from :class:`Rejection`, returned in
``outputs``.

Honesty boundary: this module is stdlib-only so it can run under
``python -I -B`` from a reference bundle. Direct ``evaluate`` calls execute
candidate code in the caller's process. Neither path is a security sandbox.
All fixtures are public; there are no held-out cases.
"""

from __future__ import annotations

from enum import Enum
from fractions import Fraction
import json
import os
import re

MATRIX_SIZE = 2
ENTRIES = MATRIX_SIZE * MATRIX_SIZE
NAIVE_RANK = MATRIX_SIZE**3
MAX_TERMS = NAIVE_RANK
"""At most eight terms: the naive algorithm already reaches rank 8."""
MAX_COEFFICIENT_ABS = Fraction(16)
MAX_DENOMINATOR = 16
MAX_COEFFICIENT_TEXT = 16
MAX_FIXTURE_CASES = 256
MAX_FIXTURE_ENTRY_ABS = 10**6
MAX_FIXTURE_BYTES = 1 << 20
FIXTURE_SETS = ("smoke_cases", "main_cases")
FIXTURE_SCHEMA = "libreevolve.matrix_2x2_case_set.v1"
VERIFIER_SCHEMA = "libreevolve.examples.matrix_multiplication.verdict.v1"

_RATIONAL_TEXT = re.compile(r"-?[0-9]{1,6}(?:/[0-9]{1,6})?")


class Rejection(str, Enum):
    """Typed reasons a candidate decomposition is rejected."""

    CANDIDATE_LOAD_FAILED = "candidate_load_failed"
    MISSING_SOLVE = "missing_solve"
    CANDIDATE_RAISED = "candidate_raised"
    MALFORMED_OUTPUT = "malformed_output"
    TERM_COUNT_OUT_OF_RANGE = "term_count_out_of_range"
    WRONG_FACTOR_LENGTH = "wrong_factor_length"
    NON_EXACT_COEFFICIENT = "non_exact_coefficient"
    COEFFICIENT_OUT_OF_RANGE = "coefficient_out_of_range"
    FIXTURES_UNAVAILABLE = "fixtures_unavailable"
    FIXTURE_MISMATCH = "fixture_mismatch"
    TENSOR_MISMATCH = "tensor_mismatch"


Factor = tuple[Fraction, Fraction, Fraction, Fraction]
Term = tuple[Factor, Factor, Factor]
Matrix = tuple[int, int, int, int]


class _Rejected(Exception):
    def __init__(self, reason: Rejection, detail: str) -> None:
        super().__init__(detail)
        self.reason = reason
        self.detail = detail


def _coefficient(value: object, label: str) -> Fraction:
    # Exact types only; subclasses (bool, int or Fraction subclasses) are refused
    # so nothing can override arithmetic or comparison.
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


def parse_terms(raw: object) -> tuple[Term, ...]:
    """Snapshot ``raw`` into exact immutable terms or raise ``_Rejected``."""
    if type(raw) not in (list, tuple):
        raise _Rejected(
            Rejection.MALFORMED_OUTPUT,
            f"solve() must return a list of [u, v, w] terms, got {type(raw).__name__}",
        )
    items = tuple(raw)
    if not 1 <= len(items) <= MAX_TERMS:
        raise _Rejected(
            Rejection.TERM_COUNT_OUT_OF_RANGE,
            f"expected 1 to {MAX_TERMS} terms, got {len(items)}",
        )
    shaped = []
    for index, item in enumerate(items):
        if type(item) not in (list, tuple) or len(item) != 3:
            raise _Rejected(Rejection.MALFORMED_OUTPUT, f"term {index} must be a [u, v, w] triple")
        factors = []
        for name, factor in zip("uvw", tuple(item)):
            if type(factor) not in (list, tuple):
                raise _Rejected(
                    Rejection.MALFORMED_OUTPUT, f"term {index} {name} must be a list"
                )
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
        terms.append(exact)
    return tuple(terms)  # type: ignore[return-value]


def matmul_tensor() -> tuple[tuple[tuple[int, ...], ...], ...]:
    """The 4x4x4 tensor ``T[i][j][k]`` of 2x2 matrix multiplication (row-major)."""
    tensor = [[[0] * ENTRIES for _ in range(ENTRIES)] for _ in range(ENTRIES)]
    n = MATRIX_SIZE
    for row in range(n):
        for col in range(n):
            for inner in range(n):
                tensor[row * n + inner][inner * n + col][row * n + col] = 1
    return tuple(tuple(tuple(plane) for plane in layer) for layer in tensor)


def recomputed_rank(terms: tuple[Term, ...]) -> int:
    """Number of terms whose three factors are all non-zero."""
    return sum(1 for term in terms if all(any(c != 0 for c in f) for f in term))


def apply_terms(terms: tuple[Term, ...], a: Matrix, b: Matrix) -> tuple[Fraction, ...]:
    """Run the bilinear algorithm defined by ``terms`` on row-major ``a``, ``b``."""
    out = [Fraction(0)] * ENTRIES
    for u, v, w in terms:
        left = sum((u[i] * a[i] for i in range(ENTRIES)), Fraction(0))
        right = sum((v[j] * b[j] for j in range(ENTRIES)), Fraction(0))
        product = left * right
        for k in range(ENTRIES):
            out[k] += w[k] * product
    return tuple(out)


def naive_product(a: Matrix, b: Matrix) -> tuple[int, ...]:
    """Row-major ``A @ B`` for row-major 2x2 integer matrices."""
    n = MATRIX_SIZE
    return tuple(
        sum(a[row * n + inner] * b[inner * n + col] for inner in range(n))
        for row in range(n)
        for col in range(n)
    )


def _fixture_matrix(value: object, label: str) -> Matrix:
    if type(value) is not list or len(value) != MATRIX_SIZE:
        raise _Rejected(Rejection.FIXTURES_UNAVAILABLE, f"{label} is not a 2x2 matrix")
    flat = []
    for row in value:
        if type(row) is not list or len(row) != MATRIX_SIZE:
            raise _Rejected(Rejection.FIXTURES_UNAVAILABLE, f"{label} is not a 2x2 matrix")
        for entry in row:
            if type(entry) is not int or abs(entry) > MAX_FIXTURE_ENTRY_ABS:
                raise _Rejected(
                    Rejection.FIXTURES_UNAVAILABLE, f"{label} has a non-integer or huge entry"
                )
            flat.append(entry)
    return tuple(flat)  # type: ignore[return-value]


def load_fixture_set(directory: str, name: str) -> tuple[tuple[Matrix, Matrix], ...]:
    """Load and validate one public fixture set; raise ``_Rejected`` on any defect."""
    path = os.path.join(directory, name + ".json")
    try:
        with open(path, "rb") as handle:
            data = handle.read(MAX_FIXTURE_BYTES + 1)
        if len(data) > MAX_FIXTURE_BYTES:
            raise ValueError("fixture file too large")
        document = json.loads(data.decode("utf-8"))
    except (OSError, ValueError, UnicodeDecodeError) as exc:
        raise _Rejected(
            Rejection.FIXTURES_UNAVAILABLE, f"{name}: {type(exc).__name__}"
        ) from None
    if (
        type(document) is not dict
        or document.get("schema") != FIXTURE_SCHEMA
        or document.get("id") != name
        or type(document.get("cases")) is not list
        or not 1 <= len(document["cases"]) <= MAX_FIXTURE_CASES
    ):
        raise _Rejected(Rejection.FIXTURES_UNAVAILABLE, f"{name}: unexpected fixture document")
    cases = []
    for index, case in enumerate(document["cases"]):
        if type(case) is not dict or set(case) != {"a", "b"}:
            raise _Rejected(Rejection.FIXTURES_UNAVAILABLE, f"{name} case {index} is malformed")
        cases.append(
            (
                _fixture_matrix(case["a"], f"{name} case {index} a"),
                _fixture_matrix(case["b"], f"{name} case {index} b"),
            )
        )
    return tuple(cases)


def load_fixtures(directory: str) -> dict[str, tuple[tuple[Matrix, Matrix], ...]]:
    """Load every set in :data:`FIXTURE_SETS` from ``directory``."""
    return {name: load_fixture_set(directory, name) for name in FIXTURE_SETS}


def check_decomposition(
    terms: tuple[Term, ...], fixtures: dict[str, tuple[tuple[Matrix, Matrix], ...]]
) -> int:
    """Return the recomputed rank of a correct decomposition or raise ``_Rejected``."""
    for name, cases in fixtures.items():
        for index, (a, b) in enumerate(cases):
            got = apply_terms(terms, a, b)
            want = naive_product(a, b)
            for k in range(ENTRIES):
                if got[k] != want[k]:
                    raise _Rejected(
                        Rejection.FIXTURE_MISMATCH,
                        f"{name} case {index}: C[{k // MATRIX_SIZE}][{k % MATRIX_SIZE}]"
                        f" is {got[k]}, expected {want[k]}",
                    )
    target = matmul_tensor()
    for i in range(ENTRIES):
        for j in range(ENTRIES):
            for k in range(ENTRIES):
                total = sum((u[i] * v[j] * w[k] for u, v, w in terms), Fraction(0))
                if total != target[i][j][k]:
                    raise _Rejected(
                        Rejection.TENSOR_MISMATCH,
                        f"tensor entry ({i}, {j}, {k}) is {total}, expected {target[i][j][k]}",
                    )
    return recomputed_rank(terms)


def default_fixture_dir() -> str:
    """The ``fixtures`` directory next to this file."""
    return os.path.join(os.path.dirname(os.path.abspath(__file__)), "fixtures")


def verify(raw: object, fixture_dir: str | None = None) -> dict:
    """Verify candidate output against the fixtures and the tensor; never raises."""
    try:
        fixtures = load_fixtures(fixture_dir if fixture_dir is not None else default_fixture_dir())
        terms = parse_terms(raw)
        rank = check_decomposition(terms, fixtures)
    except _Rejected as exc:
        return _verdict(None, None, exc.reason, exc.detail)
    except Exception as exc:  # a hostile container can raise while being read
        return _verdict(None, None, Rejection.MALFORMED_OUTPUT, type(exc).__name__)
    cases = sum(len(cases) for cases in fixtures.values())
    return _verdict(rank, cases, None, None)


def _verdict(
    rank: int | None, cases: int | None, reason: Rejection | None, detail: str | None
) -> dict:
    return {
        "schema": VERIFIER_SCHEMA,
        "is_valid": reason is None,
        "inverse_rank": 1.0 / rank if rank else 0.0,
        "rank": rank,
        "reason": reason.value if reason is not None else None,
        "detail": detail,
        "fixture_sets": list(FIXTURE_SETS),
        "fixture_cases_checked": cases,
        "tensor_checked": reason is None,
    }


def _metrics(verdict: dict) -> dict:
    return {
        "inverse_rank": verdict["inverse_rank"],
        "is_valid": verdict["is_valid"],
        "outputs": verdict,
    }


def evaluate(code: str) -> dict:
    """Cascade entry point: run ``solve(2)`` from ``code`` and verify it."""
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
        # A hostile container can still raise while being read.
        return _metrics(_verdict(None, None, Rejection.MALFORMED_OUTPUT, type(exc).__name__))


def reference_cases(root: str) -> list:
    """Reference-bundle phase 1: the single case is the matrix size."""
    del root
    return [MATRIX_SIZE]


def reference_score(root: str, cases: list, outputs: list) -> dict:
    """Reference-bundle phase 2: verify the candidate's JSON output."""
    if cases != [MATRIX_SIZE] or type(outputs) is not list or len(outputs) != 1:
        verdict = _verdict(None, None, Rejection.MALFORMED_OUTPUT, "expected one output for one case")
    else:
        verdict = verify(outputs[0], os.path.join(root, "fixtures"))
    return {
        "is_valid": verdict["is_valid"],
        "score": verdict["inverse_rank"],
        "rank": verdict["rank"],
        "reason": verdict["reason"],
    }
