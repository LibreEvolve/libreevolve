"""Strict, deterministic verifier for 26 circles in the unit square.

Problem (AlphaEvolve, arXiv:2506.13131, Appendix B): place 26 disjoint
circles inside ``[0, 1] x [0, 1]`` and maximize the sum of their radii. The
candidate defines ``solve(n=26)`` and returns 26 ``(x, y, r)`` triples.

Two entry points share one checker:

* ``evaluate(code)`` is the normal cascade validator. The engine runs it in its
  local validator subprocess under the configured evaluator timeout; it
  executes the candidate in that process and calls ``solve(26)``.
* ``reference_cases(root)`` and ``reference_score(root, cases, outputs)`` let
  this file serve as the verifier of a hash-pinned reference bundle
  (``libreevolve.core.reference_verifier``). There the candidate runs in a
  separate ``python -I`` process and this file only sees its JSON outputs.

Exactness: every coordinate is converted to a :class:`fractions.Fraction`
before any arithmetic. Floats convert exactly, so no comparison rounds and no
square root is taken, and the verdict is identical on every platform. The
only slack is :data:`TOLERANCE`, exactly ``2**-40`` (about ``9.09e-13``),
applied to every inequality:

* containment: ``x - r >= -TOLERANCE`` and ``x + r <= 1 + TOLERANCE``
  (same for ``y``);
* separation: ``|c_i - c_j|^2 >= (r_i + r_j - TOLERANCE)^2``.

The tolerance lets touching circles built in float arithmetic pass. It is a
power of two so the boundary itself is a representable float and can be
tested exactly. It can inflate the score by less than ``26 * TOLERANCE``
(under ``2.4e-11``): shrinking every radius of an accepted packing by
``TOLERANCE`` yields a packing that is valid with no slack at all.

The score is recomputed from the returned radii; nothing the candidate reports
about its own score is read. The input is snapshotted into immutable exact
values before any check, so later mutation of the returned objects cannot
change the verdict. Every rejection carries one typed reason from
:class:`Rejection`, returned in ``outputs`` (the only free-form channel the
engine's evaluate contract allows).

Honesty boundary: this module is stdlib-only so it can run under
``python -I -B`` from a reference bundle. Direct ``evaluate`` calls execute
candidate code in the caller's process. Neither path is a security sandbox.
There are no held-out variants: the problem is a single public instance.
"""

from __future__ import annotations

from enum import Enum
from fractions import Fraction
import math

TARGET_CIRCLES = 26
CONTAINER_SIZE = Fraction(1)
TOLERANCE = Fraction(1, 2**40)
"""Absolute slack on every containment and separation inequality (2**-40)."""

VERIFIER_SCHEMA = "libreevolve.examples.circle_packing.verdict.v1"


class Rejection(str, Enum):
    """Typed reasons a candidate packing is rejected."""

    CANDIDATE_LOAD_FAILED = "candidate_load_failed"
    MISSING_SOLVE = "missing_solve"
    CANDIDATE_RAISED = "candidate_raised"
    MALFORMED_OUTPUT = "malformed_output"
    WRONG_COUNT = "wrong_count"
    NON_FINITE = "non_finite"
    NON_POSITIVE_RADIUS = "non_positive_radius"
    OUT_OF_BOUNDS = "out_of_bounds"
    OVERLAP = "overlap"


class _Rejected(Exception):
    def __init__(self, reason: Rejection, detail: str) -> None:
        super().__init__(detail)
        self.reason = reason
        self.detail = detail


def _exact(value: object, label: str) -> Fraction:
    # Exact ints (never bools) and floats, including float subclasses such as
    # numpy.float64. float.as_integer_ratio is called unbound so a subclass
    # cannot override the conversion.
    if type(value) is int:
        return Fraction(value)
    if isinstance(value, float):
        if not math.isfinite(float.__float__(value)):
            raise _Rejected(Rejection.NON_FINITE, f"{label} is not finite")
        numerator, denominator = float.as_integer_ratio(value)
        return Fraction(numerator, denominator)
    raise _Rejected(
        Rejection.MALFORMED_OUTPUT,
        f"{label} must be a float or int, got {type(value).__name__}",
    )


def parse_circles(raw: object) -> tuple[tuple[Fraction, Fraction, Fraction], ...]:
    """Snapshot ``raw`` into exact immutable circles or raise ``_Rejected``."""
    if type(raw) not in (list, tuple):
        raise _Rejected(
            Rejection.MALFORMED_OUTPUT,
            f"solve() must return a list of circles, got {type(raw).__name__}",
        )
    items = tuple(raw)
    if len(items) != TARGET_CIRCLES:
        raise _Rejected(
            Rejection.WRONG_COUNT,
            f"expected {TARGET_CIRCLES} circles, got {len(items)}",
        )
    shaped = []
    for index, item in enumerate(items):
        if type(item) not in (list, tuple):
            raise _Rejected(
                Rejection.MALFORMED_OUTPUT, f"circle {index} must be an (x, y, r) triple"
            )
        triple = tuple(item)
        if len(triple) != 3:
            raise _Rejected(
                Rejection.MALFORMED_OUTPUT, f"circle {index} must be an (x, y, r) triple"
            )
        shaped.append(triple)
    parsed = []
    for index, (x, y, r) in enumerate(shaped):
        parsed.append(
            (
                _exact(x, f"circle {index} x"),
                _exact(y, f"circle {index} y"),
                _exact(r, f"circle {index} r"),
            )
        )
    for index, (_, _, r) in enumerate(parsed):
        if r <= 0:
            raise _Rejected(Rejection.NON_POSITIVE_RADIUS, f"circle {index} radius is not positive")
    return tuple(parsed)


def check_packing(circles: tuple[tuple[Fraction, Fraction, Fraction], ...]) -> Fraction:
    """Return the exact sum of radii of a valid packing or raise ``_Rejected``."""
    low = -TOLERANCE
    high = CONTAINER_SIZE + TOLERANCE
    for index, (x, y, r) in enumerate(circles):
        if x - r < low or x + r > high or y - r < low or y + r > high:
            raise _Rejected(Rejection.OUT_OF_BOUNDS, f"circle {index} leaves the unit square")
    for i, (xi, yi, ri) in enumerate(circles):
        for j in range(i + 1, len(circles)):
            xj, yj, rj = circles[j]
            reach = ri + rj - TOLERANCE
            dx, dy = xi - xj, yi - yj
            if reach > 0 and dx * dx + dy * dy < reach * reach:
                raise _Rejected(Rejection.OVERLAP, f"circles {i} and {j} overlap")
    return sum((r for _, _, r in circles), Fraction(0))


def verify(raw: object) -> dict:
    """Verify candidate output; never raises. Returns a typed verdict record."""
    try:
        total = check_packing(parse_circles(raw))
    except _Rejected as exc:
        return _verdict(None, exc.reason, exc.detail)
    return _verdict(total, None, None)


def _verdict(total: Fraction | None, reason: Rejection | None, detail: str | None) -> dict:
    return {
        "schema": VERIFIER_SCHEMA,
        "is_valid": reason is None,
        "sum_radii": float(total) if total is not None else 0.0,
        "reason": reason.value if reason is not None else None,
        "detail": detail,
        "circle_count": TARGET_CIRCLES,
        "tolerance": "2**-40",
    }


def _metrics(verdict: dict) -> dict:
    return {
        "sum_radii": verdict["sum_radii"],
        "is_valid": verdict["is_valid"],
        "outputs": verdict,
    }


def evaluate(code: str) -> dict:
    """Cascade entry point: run ``solve(26)`` from ``code`` and verify it."""
    namespace: dict = {"__name__": "_libreevolve_candidate"}
    try:
        exec(compile(code, "<candidate>", "exec"), namespace)  # noqa: S102
    except BaseException as exc:  # includes candidate SystemExit
        return _metrics(_verdict(None, Rejection.CANDIDATE_LOAD_FAILED, type(exc).__name__))
    solve = namespace.get("solve")
    if not callable(solve):
        return _metrics(_verdict(None, Rejection.MISSING_SOLVE, "solve is not defined"))
    try:
        raw = solve(TARGET_CIRCLES)
    except BaseException as exc:
        return _metrics(_verdict(None, Rejection.CANDIDATE_RAISED, type(exc).__name__))
    try:
        return _metrics(verify(raw))
    except BaseException as exc:
        # A hostile float subclass or container can still raise while being read.
        return _metrics(_verdict(None, Rejection.MALFORMED_OUTPUT, type(exc).__name__))


def reference_cases(root: str) -> list:
    """Reference-bundle phase 1: the single case is the circle count."""
    del root
    return [TARGET_CIRCLES]


def reference_score(root: str, cases: list, outputs: list) -> dict:
    """Reference-bundle phase 2: verify the candidate's JSON output."""
    del root
    if (
        type(cases) is not list
        or any(type(case) is not int for case in cases)
        or cases != [TARGET_CIRCLES]
        or type(outputs) is not list
        or len(outputs) != 1
    ):
        verdict = _verdict(None, Rejection.MALFORMED_OUTPUT, "expected one output for one case")
    else:
        verdict = verify(outputs[0])
    return {
        "is_valid": verdict["is_valid"],
        "score": verdict["sum_radii"],
        "reason": verdict["reason"],
    }
