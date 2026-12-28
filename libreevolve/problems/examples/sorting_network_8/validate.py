"""Exhaustive, deterministic verifier for 8-input sorting networks (#257).

The candidate defines ``network(n=8)`` and returns a list of comparators
``(i, j)``: distinct wire indexes in ``0..7``. A comparator puts the smaller
value on wire ``min(i, j)`` and the larger on ``max(i, j)``; pair order is
normalized before the comparator is applied.

Correctness is checked exhaustively with the 0-1 principle (Knuth, *The Art of
Computer Programming*, Vol. 3, 2nd ed., Section 5.3.4, Theorem Z): a
comparator network sorts every input iff it sorts all ``2**8 = 256`` binary
inputs. Every binary input is checked; nothing is sampled.

Limits: at most :data:`MAX_COMPARATORS` comparators and depth at most
:data:`MAX_DEPTH`. Depth is the number of parallel layers when each
comparator is placed in the earliest layer after every earlier comparator
that shares one of its wires. The comparator count is checked before any
comparator is read, so an oversized list is rejected cheaply.

Score: an invalid network scores 0.0. A valid network with ``c``
comparators and depth ``d`` scores
``1 - (c * (MAX_DEPTH + 1) + d) / ((MAX_COMPARATORS + 1) * (MAX_DEPTH + 1))``,
which is in ``(0, 1)`` and orders networks by comparator count first and
depth second. The score, count and depth are recomputed here from the
returned comparators; nothing the candidate reports about itself is read.
Every rejection carries one typed reason from :class:`Rejection`, returned in
``outputs``.

Two entry points share one checker. :func:`evaluate` is the cascade
validator, run by the engine's local validator subprocess under the evaluator
timeout (``eval_timeout_sec``); it calls ``network(8)``.
:func:`reference_cases` and :func:`reference_score` let this file be the
verifier of a hash-pinned reference bundle
(``libreevolve.core.reference_verifier``): the candidate then runs in its own
``python -I`` process and this file sees only its JSON outputs.

Honesty boundary: stdlib-only so it runs under ``python -I -B``. Direct
``evaluate`` calls execute candidate code in the caller's process. Neither
path is a security sandbox. Known minimum sizes and depths are cited in the
README; this module makes no claim that any candidate reaches them.
"""

from __future__ import annotations

from enum import Enum
from fractions import Fraction

WIRE_COUNT = 8
MAX_COMPARATORS = 64
MAX_DEPTH = 28
TOTAL_BINARY_INPUTS = 2**WIRE_COUNT
VERIFIER_SCHEMA = "libreevolve.examples.sorting_network_8.verdict.v1"


class Rejection(str, Enum):
    """Typed reasons a candidate network is rejected."""

    CANDIDATE_LOAD_FAILED = "candidate_load_failed"
    MISSING_NETWORK = "missing_network"
    CANDIDATE_RAISED = "candidate_raised"
    MALFORMED_OUTPUT = "malformed_output"
    TOO_MANY_COMPARATORS = "too_many_comparators"
    MALFORMED_COMPARATOR = "malformed_comparator"
    COMPARATOR_OUT_OF_RANGE = "comparator_out_of_range"
    SELF_COMPARATOR = "self_comparator"
    TOO_DEEP = "too_deep"
    UNSORTED = "unsorted"


class _Rejected(Exception):
    def __init__(self, reason: Rejection, detail: str, **extra: object) -> None:
        super().__init__(detail)
        self.reason = reason
        self.detail = detail
        self.extra = extra


def parse_network(raw: object) -> tuple[tuple[int, int], ...]:
    """Snapshot ``raw`` into normalized comparators or raise ``_Rejected``."""
    if type(raw) not in (list, tuple):
        raise _Rejected(
            Rejection.MALFORMED_OUTPUT,
            f"network() must return a list of comparators, got {type(raw).__name__}",
        )
    if len(raw) > MAX_COMPARATORS:
        raise _Rejected(
            Rejection.TOO_MANY_COMPARATORS,
            f"{len(raw)} comparators exceed the limit of {MAX_COMPARATORS}",
        )
    items = tuple(raw)
    pairs = []
    for index, item in enumerate(items):
        if type(item) not in (list, tuple) or len(item) != 2:
            raise _Rejected(
                Rejection.MALFORMED_COMPARATOR, f"comparator {index} must be an (i, j) pair"
            )
        left, right = tuple(item)
        if type(left) is not int or type(right) is not int:
            raise _Rejected(
                Rejection.MALFORMED_COMPARATOR, f"comparator {index} wires must be plain ints"
            )
        pairs.append((left, right))
    for index, (left, right) in enumerate(pairs):
        if not (0 <= left < WIRE_COUNT and 0 <= right < WIRE_COUNT):
            raise _Rejected(
                Rejection.COMPARATOR_OUT_OF_RANGE,
                f"comparator {index} uses a wire outside 0..{WIRE_COUNT - 1}",
            )
        if left == right:
            raise _Rejected(Rejection.SELF_COMPARATOR, f"comparator {index} compares wire {left} with itself")
    return tuple((min(left, right), max(left, right)) for left, right in pairs)


def network_depth(comparators: tuple[tuple[int, int], ...]) -> int:
    """Number of parallel layers under earliest-layer placement."""
    layer_by_wire = [0] * WIRE_COUNT
    depth = 0
    for low, high in comparators:
        layer = max(layer_by_wire[low], layer_by_wire[high]) + 1
        layer_by_wire[low] = layer_by_wire[high] = layer
        depth = max(depth, layer)
    return depth


def apply_to_bits(mask: int, comparators: tuple[tuple[int, int], ...]) -> int:
    """Apply the network to a binary input; bit ``w`` of ``mask`` is wire ``w``."""
    for low, high in comparators:
        # Swap when the lower wire holds 1 and the higher wire holds 0.
        if (mask >> low) & 1 and not (mask >> high) & 1:
            mask ^= (1 << low) | (1 << high)
    return mask


def _is_sorted_mask(mask: int) -> bool:
    # Ascending order: every 1 sits above every 0, so the 1 bits are the top
    # popcount(mask) wires.
    ones = bin(mask).count("1")
    return mask == ((1 << WIRE_COUNT) - 1) ^ ((1 << (WIRE_COUNT - ones)) - 1)


def sorted_input_count(comparators: tuple[tuple[int, int], ...]) -> tuple[int, int | None]:
    """Count binary inputs the network sorts; also return the first failure."""
    count = 0
    first_failure = None
    for mask in range(TOTAL_BINARY_INPUTS):
        if _is_sorted_mask(apply_to_bits(mask, comparators)):
            count += 1
        elif first_failure is None:
            first_failure = mask
    return count, first_failure


def network_score(comparator_count: int, depth: int) -> float:
    """Score of a valid network: fewer comparators first, then lower depth."""
    rank = Fraction(comparator_count * (MAX_DEPTH + 1) + depth)
    scale = Fraction((MAX_COMPARATORS + 1) * (MAX_DEPTH + 1))
    return float(1 - rank / scale)


def check_network(comparators: tuple[tuple[int, int], ...]) -> dict:
    """Verdict for a parsed network; raises ``_Rejected`` when it is invalid."""
    depth = network_depth(comparators)
    if depth > MAX_DEPTH:
        raise _Rejected(
            Rejection.TOO_DEEP,
            f"depth {depth} exceeds the limit of {MAX_DEPTH}",
            comparator_count=len(comparators),
            depth=depth,
        )
    count, first_failure = sorted_input_count(comparators)
    if first_failure is not None:
        bits = [(first_failure >> wire) & 1 for wire in range(WIRE_COUNT)]
        raise _Rejected(
            Rejection.UNSORTED,
            f"the network leaves binary input {bits} unsorted",
            comparator_count=len(comparators),
            depth=depth,
            sorted_input_count=count,
            counterexample=bits,
        )
    return _verdict(Fraction(network_score(len(comparators), depth)), len(comparators), depth, count)


def verify(raw: object) -> dict:
    """Verify candidate output; never raises on ``_Rejected``."""
    try:
        return check_network(parse_network(raw))
    except _Rejected as exc:
        return _rejection(exc.reason, exc.detail, **exc.extra)


def _verdict(score: Fraction, comparator_count: int, depth: int, sorted_inputs: int) -> dict:
    return {
        "schema": VERIFIER_SCHEMA,
        "is_valid": True,
        "network_score": float(score),
        "comparator_count": comparator_count,
        "depth": depth,
        "sorted_input_count": sorted_inputs,
        "binary_inputs_checked": TOTAL_BINARY_INPUTS,
        "reason": None,
        "detail": None,
        "counterexample": None,
        "wire_count": WIRE_COUNT,
        "max_comparators": MAX_COMPARATORS,
        "max_depth": MAX_DEPTH,
    }


def _rejection(
    reason: Rejection,
    detail: str,
    *,
    comparator_count: int = 0,
    depth: int = 0,
    sorted_input_count: int = 0,
    counterexample: list | None = None,
) -> dict:
    verdict = _verdict(Fraction(0), comparator_count, depth, sorted_input_count)
    verdict.update(
        is_valid=False,
        reason=reason.value,
        detail=detail,
        counterexample=counterexample,
        binary_inputs_checked=TOTAL_BINARY_INPUTS if reason is Rejection.UNSORTED else 0,
    )
    return verdict


def _metrics(verdict: dict) -> dict:
    return {
        "network_score": verdict["network_score"],
        "comparator_count": float(verdict["comparator_count"]),
        "depth": float(verdict["depth"]),
        "is_valid": verdict["is_valid"],
        "outputs": verdict,
    }


def evaluate(code: str) -> dict:
    """Cascade entry point: run ``network(8)`` from ``code`` and verify it."""
    namespace: dict = {"__name__": "_libreevolve_candidate"}
    try:
        exec(compile(code, "<candidate>", "exec"), namespace)  # noqa: S102
    except BaseException as exc:  # includes candidate SystemExit
        return _metrics(_rejection(Rejection.CANDIDATE_LOAD_FAILED, type(exc).__name__))
    network = namespace.get("network")
    if not callable(network):
        return _metrics(_rejection(Rejection.MISSING_NETWORK, "network is not defined"))
    try:
        raw = network(WIRE_COUNT)
    except BaseException as exc:
        return _metrics(_rejection(Rejection.CANDIDATE_RAISED, type(exc).__name__))
    try:
        return _metrics(verify(raw))
    except BaseException as exc:
        # A hostile container can still raise while being read.
        return _metrics(_rejection(Rejection.MALFORMED_OUTPUT, type(exc).__name__))


def reference_cases(root: str) -> list:
    """Reference-bundle phase 1: the single case is the wire count."""
    del root
    return [WIRE_COUNT]


def reference_score(root: str, cases: list, outputs: list) -> dict:
    """Reference-bundle phase 2: verify the candidate's JSON output."""
    del root
    if (
        type(cases) is not list
        or any(type(case) is not int for case in cases)
        or cases != [WIRE_COUNT]
        or type(outputs) is not list
        or len(outputs) != 1
    ):
        verdict = _rejection(Rejection.MALFORMED_OUTPUT, "expected one output for one case")
    else:
        verdict = verify(outputs[0])
    return {
        "is_valid": verdict["is_valid"],
        "score": verdict["network_score"],
        "reason": verdict["reason"],
        "comparator_count": verdict["comparator_count"],
        "depth": verdict["depth"],
    }
