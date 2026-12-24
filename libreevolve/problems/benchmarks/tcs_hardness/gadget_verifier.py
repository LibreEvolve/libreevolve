"""Exhaustive verifier for small MAX-k-CUT gadgets.

A gadget reduces a *source constraint* ``f`` on ``p`` primary variables over
the alphabet ``{0, ..., k-1}`` to a weighted MAX-k-CUT instance: weighted
edges on the primary variables plus ``a`` auxiliary variables, where an edge
``(u, v, w)`` is satisfied (contributes ``w``) exactly when ``u`` and ``v``
receive different labels.

For every primary assignment ``x`` the *gadget value* is
``best(x) = max over auxiliary labels y of the satisfied weight``. The
verifier enumerates all ``k ** (p + a)`` labelings and reports

* ``completeness``: ``min best(x)`` over the accepting assignments of ``f``;
* ``soundness``: ``max best(x)`` over the rejecting assignments;
* ``gap = completeness - soundness`` and ``ratio = soundness / completeness``;
* ``uniform_completeness``: whether every accepting assignment attains the
  same value (the strict gadget form of Trevisan, Sorkin, Sudan and
  Williamson), with witnesses for the worst accepting and the best
  rejecting assignment.

The source constraint is given as its full truth table: the list of
accepting tuples in ``{0, ..., k-1} ** p``; every other tuple rejects.

Exactness
    Weights are positive rationals parsed without rounding and scaled to
    integers by their common denominator. Enumeration uses NumPy ``int64``
    sums, guarded so that the total scaled weight is below ``2**62``; every
    reported value is a :class:`fractions.Fraction`. Floats in a result are
    display approximations only.

Honesty boundary
    Only small gadgets (at most ``MAX_ASSIGNMENTS`` labelings) are checked
    exhaustively. The shipped baselines are elementary gadgets with easily
    derived values; none reproduces a published gadget or hardness ratio,
    and nothing here imports search, sampling or LLM code.
"""
from __future__ import annotations

from dataclasses import dataclass
from fractions import Fraction
import math
import numbers
from typing import Any, Iterable, Mapping, Sequence

import numpy as np

RECORD_SCHEMA = "libreevolve.tcs_hardness.gadget_verification"
SCHEMA_VERSION = 1

MAX_ALPHABET = 8
MAX_ASSIGNMENTS = 1 << 20
MAX_EDGES = 512
_INT64_GUARD = 1 << 62


class GadgetInputError(ValueError):
    """The supplied gadget could not be parsed or is out of range."""


@dataclass(frozen=True)
class GadgetVerification:
    """Outcome of exhaustively verifying one gadget.

    ``valid`` requires a well-formed gadget with ``completeness >
    soundness`` and every supplied claim met: ``claimed_completeness <=
    completeness``, ``claimed_soundness >= soundness`` and ``claimed_ratio
    >= ratio``.
    """

    valid: bool
    k: int | None
    primary: int | None
    auxiliary: int | None
    edge_count: int | None
    total_weight: Fraction | None
    completeness: Fraction | None
    soundness: Fraction | None
    gap: Fraction | None
    ratio: Fraction | None
    uniform_completeness: bool | None
    completeness_witness: tuple[int, ...]
    soundness_witness: tuple[int, ...]
    assignments_checked: int
    issues: tuple[str, ...]

    def to_record(self) -> dict[str, Any]:
        """JSON-safe summary; fractions become ``"p/q"`` strings."""

        return {
            "schema": RECORD_SCHEMA,
            "version": SCHEMA_VERSION,
            "valid": self.valid,
            "k": self.k,
            "primary": self.primary,
            "auxiliary": self.auxiliary,
            "edge_count": self.edge_count,
            "total_weight": _fraction_to_json(self.total_weight),
            "completeness": _fraction_to_json(self.completeness),
            "soundness": _fraction_to_json(self.soundness),
            "gap": _fraction_to_json(self.gap),
            "ratio": _fraction_to_json(self.ratio),
            "ratio_approx": None if self.ratio is None else float(self.ratio),
            "uniform_completeness": self.uniform_completeness,
            "completeness_witness": list(self.completeness_witness),
            "soundness_witness": list(self.soundness_witness),
            "assignments_checked": self.assignments_checked,
            "issues": list(self.issues),
        }


def _fraction_to_json(value: Fraction | None) -> int | str | None:
    if value is None:
        return None
    return value.numerator if value.denominator == 1 else str(value)


# --- parsing -------------------------------------------------------------------


def _as_int(value: object, where: str) -> int:
    if isinstance(value, bool) or not isinstance(value, numbers.Integral):
        raise GadgetInputError(f"{where} must be an integer")
    return int(value)


def _as_list(value: object, where: str) -> list[Any]:
    tolist = getattr(value, "tolist", None)
    if callable(tolist):
        value = tolist()
    if isinstance(value, (str, bytes, Mapping)) or not isinstance(value, Iterable):
        raise GadgetInputError(f"{where} must be a sequence")
    return list(value)


def _parse_rational(value: object, where: str) -> Fraction:
    if isinstance(value, bool):
        raise GadgetInputError(f"{where}: booleans are not numbers")
    if isinstance(value, numbers.Integral):
        return Fraction(int(value))
    if isinstance(value, Fraction):
        return value
    if isinstance(value, float):
        if not math.isfinite(value):
            raise GadgetInputError(f"{where}: {value!r} is not finite")
        return Fraction(value)
    if isinstance(value, str):
        try:
            return Fraction(value.strip())
        except (ValueError, ZeroDivisionError) as exc:
            raise GadgetInputError(f"{where}: {value!r} is not an exact rational") from exc
    raise GadgetInputError(f"{where}: unsupported type {type(value).__name__}")


def _parse_accepting(
    accepting: object, k: int, primary: int
) -> set[tuple[int, ...]]:
    rows = _as_list(accepting, "accepting")
    if len(rows) > k**primary:
        raise GadgetInputError("accepting lists more tuples than exist")
    table: set[tuple[int, ...]] = set()
    for i, row in enumerate(rows):
        values = tuple(_as_int(x, f"accepting[{i}]") for x in _as_list(row, f"accepting[{i}]"))
        if len(values) != primary:
            raise GadgetInputError(f"accepting[{i}] must have {primary} labels")
        if any(not 0 <= x < k for x in values):
            raise GadgetInputError(f"accepting[{i}] has a label outside 0..{k - 1}")
        if values in table:
            raise GadgetInputError(f"accepting[{i}] repeats {values}")
        table.add(values)
    if not table:
        raise GadgetInputError("the source constraint accepts no assignment")
    if len(table) == k**primary:
        raise GadgetInputError("the source constraint rejects no assignment")
    return table


def _parse_edges(
    edges: object, variables: int
) -> list[tuple[int, int, Fraction]]:
    rows = _as_list(edges, "edges")
    if not rows:
        raise GadgetInputError("a gadget needs at least one edge")
    if len(rows) > MAX_EDGES:
        raise GadgetInputError(f"at most {MAX_EDGES} edges are supported")
    parsed = []
    for i, row in enumerate(rows):
        items = _as_list(row, f"edges[{i}]")
        if len(items) not in (2, 3):
            raise GadgetInputError(f"edges[{i}] must be [u, v] or [u, v, weight]")
        u = _as_int(items[0], f"edges[{i}][0]")
        v = _as_int(items[1], f"edges[{i}][1]")
        weight = _parse_rational(items[2], f"edges[{i}][2]") if len(items) == 3 else Fraction(1)
        if not (0 <= u < variables and 0 <= v < variables):
            raise GadgetInputError(f"edges[{i}] has a variable outside 0..{variables - 1}")
        if u == v:
            raise GadgetInputError(f"edges[{i}] is a loop; it can never be cut")
        if weight <= 0:
            raise GadgetInputError(f"edges[{i}] weight must be positive")
        parsed.append((u, v, weight))
    return parsed


def _optional_claim(value: object, where: str) -> Fraction | None:
    return None if value is None else _parse_rational(value, where)


# --- verification --------------------------------------------------------------


def verify_max_k_cut_gadget(
    k: object,
    primary: object,
    auxiliary: object,
    accepting: object,
    edges: object,
    *,
    claimed_completeness: object = None,
    claimed_soundness: object = None,
    claimed_ratio: object = None,
) -> GadgetVerification:
    """Exhaustively verify a MAX-k-CUT gadget for a truth-table constraint.

    Variables ``0..primary-1`` are primary and ``primary..primary+auxiliary-1``
    auxiliary. ``edges`` holds ``[u, v]`` (weight 1) or ``[u, v, weight]``.
    Malformed input yields ``valid=False`` with issues, never an exception.
    """

    state: dict[str, Any] = {
        "k": None,
        "primary": None,
        "auxiliary": None,
        "edges": None,
        "total": None,
        "c": None,
        "s": None,
        "uniform": None,
        "c_wit": (),
        "s_wit": (),
        "checked": 0,
    }

    def result(issues: Sequence[str]) -> GadgetVerification:
        c, s = state["c"], state["s"]
        return GadgetVerification(
            valid=not issues,
            k=state["k"],
            primary=state["primary"],
            auxiliary=state["auxiliary"],
            edge_count=state["edges"],
            total_weight=state["total"],
            completeness=c,
            soundness=s,
            gap=None if c is None else c - s,
            ratio=None if c is None or c == 0 else s / c,
            uniform_completeness=state["uniform"],
            completeness_witness=state["c_wit"],
            soundness_witness=state["s_wit"],
            assignments_checked=state["checked"],
            issues=tuple(issues),
        )

    try:
        alphabet = _as_int(k, "k")
        if not 2 <= alphabet <= MAX_ALPHABET:
            raise GadgetInputError(f"k must be in 2..{MAX_ALPHABET}")
        n_primary = _as_int(primary, "primary")
        n_aux = _as_int(auxiliary, "auxiliary")
        if n_primary < 1 or n_aux < 0:
            raise GadgetInputError("primary must be >= 1 and auxiliary >= 0")
        variables = n_primary + n_aux
        if alphabet**variables > MAX_ASSIGNMENTS:
            raise GadgetInputError(
                f"k ** (primary + auxiliary) exceeds {MAX_ASSIGNMENTS} labelings"
            )
        state.update(k=alphabet, primary=n_primary, auxiliary=n_aux)
        table = _parse_accepting(accepting, alphabet, n_primary)
        edge_list = _parse_edges(edges, variables)
        claims = (
            _optional_claim(claimed_completeness, "claimed_completeness"),
            _optional_claim(claimed_soundness, "claimed_soundness"),
            _optional_claim(claimed_ratio, "claimed_ratio"),
        )
    except GadgetInputError as exc:
        return result([str(exc)])

    state["edges"] = len(edge_list)
    total = sum((w for _, _, w in edge_list), Fraction(0))
    state["total"] = total
    scale = math.lcm(*(w.denominator for _, _, w in edge_list))
    int_weights = [int(w * scale) for _, _, w in edge_list]
    if sum(int_weights) >= _INT64_GUARD:
        return result(["scaled total weight is too large for exact int64 sums"])

    # Lexicographic labelings: variable 0 varies slowest, so the primary
    # block indexes rows after reshaping to (k**p, k**a).
    count = alphabet**variables
    labels = np.unravel_index(np.arange(count, dtype=np.int64), (alphabet,) * variables)
    values = np.zeros(count, dtype=np.int64)
    for (u, v, _), weight in zip(edge_list, int_weights):
        values += np.int64(weight) * (labels[u] != labels[v])
    state["checked"] = count
    grid = values.reshape(alphabet**n_primary, alphabet**n_aux)
    best = grid.max(axis=1)
    best_aux = grid.argmax(axis=1)

    accept_rows = []
    reject_rows = []
    for row in range(alphabet**n_primary):
        x = tuple(int(c) for c in np.unravel_index(row, (alphabet,) * n_primary))
        (accept_rows if x in table else reject_rows).append(row)

    def witness(row: int) -> tuple[int, ...]:
        flat = row * alphabet**n_aux + int(best_aux[row])
        return tuple(int(c) for c in np.unravel_index(flat, (alphabet,) * variables))

    c_row = min(accept_rows, key=lambda r: (int(best[r]), r))
    s_row = max(reject_rows, key=lambda r: (int(best[r]), -r))
    completeness = Fraction(int(best[c_row]), scale)
    soundness = Fraction(int(best[s_row]), scale)
    state["c"], state["s"] = completeness, soundness
    state["uniform"] = len({int(best[r]) for r in accept_rows}) == 1
    state["c_wit"], state["s_wit"] = witness(c_row), witness(s_row)

    issues: list[str] = []
    if completeness <= soundness:
        issues.append(
            f"no gap: completeness {completeness} does not exceed soundness {soundness}"
        )
    claim_c, claim_s, claim_r = claims
    if claim_c is not None and completeness < claim_c:
        issues.append(f"claimed_completeness {claim_c} exceeds completeness {completeness}")
    if claim_s is not None and soundness > claim_s:
        issues.append(f"claimed_soundness {claim_s} is below soundness {soundness}")
    if claim_r is not None and completeness > 0 and soundness / completeness > claim_r:
        issues.append(
            f"claimed_ratio {claim_r} is below ratio {soundness / completeness}"
        )
    return result(issues)


# --- simple valid baselines -----------------------------------------------------


def not_equal_table(k: int) -> list[tuple[int, int]]:
    """Accepting tuples of the binary constraint ``x != y`` over ``[k]``."""

    return [(a, b) for a in range(k) for b in range(k) if a != b]


def single_edge_gadget(k: int) -> dict[str, Any]:
    """``x != y`` as one edge: completeness 1, soundness 0."""

    return {"k": k, "primary": 2, "auxiliary": 0, "accepting": not_equal_table(k), "edges": [[0, 1]]}


def odd_path_gadget(length: int) -> dict[str, Any]:
    """MAX-CUT (``k = 2``) gadget for ``x != y`` as a path of odd ``length``.

    Unequal endpoints cut every edge (value ``length``); equal endpoints
    leave an odd path with an even number of label changes, so one edge is
    uncut (value ``length - 1``).
    """

    if length < 1 or length % 2 == 0:
        raise ValueError("length must be a positive odd integer")
    path = [0] + list(range(2, length + 1)) + [1]
    return {
        "k": 2,
        "primary": 2,
        "auxiliary": length - 1,
        "accepting": not_equal_table(2),
        "edges": [[path[i], path[i + 1]] for i in range(length)],
    }
