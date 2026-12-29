"""Exact Schur partition checks for search and the pinned reference bundle.

For three, four and five classes, the literature targets are 13, 44 and
160. Shorter valid partitions earn credit. The checks certify supplied
partitions, not optimality. This file is stdlib-only so both verifier
paths can use it without importing anything from the candidate workspace.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from dataclasses import dataclass
from typing import TypedDict, TypeGuard

# An explicit resource bound, independent of the target lengths.
MAX_N = 4096
TARGET_LENGTHS = {3: 13, 4: 44, 5: 160}
_CLASS_COUNTS = tuple(TARGET_LENGTHS)


@dataclass(frozen=True)
class SchurVerification:
    """A verified length or a failure reason and its offending integers.

    Reasons are invalid_k, invalid_n, invalid_parts, invalid_value,
    out_of_range, duplicate, missing, and sum. For a sum, values is the
    lexicographically first (x, y, x+y), with x <= y. Duplicate, missing,
    and out_of_range report the smallest offending integer. Structural and
    type failures have no integer witness.
    """

    valid: bool
    length: int | None = None
    reason: str | None = None
    values: tuple[int, ...] = ()


def verify_partition(parts: object, *, k: object, n: object) -> SchurVerification:
    """Verify k bounded lists/tuples partition exactly 1..n into sum-free sets.

    k must be 3, 4 or 5 and n must be in 1..MAX_N. The partition and its
    classes must be built-in lists or tuples, with no subclasses. Only plain
    integers are accepted, so booleans are rejected. Empty classes are allowed.
    Inputs are never mutated. Validation proceeds through parameter, shape,
    type, range, duplicate, coverage and sum checks in that order. The sum
    search takes O(n²) time after the bounded input has been validated.
    """
    def fail(reason: str, values: tuple[int, ...] = ()) -> SchurVerification:
        return SchurVerification(False, reason=reason, values=values)

    def plain_container(value: object) -> TypeGuard[list | tuple]:
        # Each validation pass must see the same entries and length.
        return type(value) is list or type(value) is tuple

    if type(k) is not int or k not in TARGET_LENGTHS:
        return fail("invalid_k")
    if type(n) is not int or not 1 <= n <= MAX_N:
        return fail("invalid_n")
    if (not plain_container(parts) or len(parts) != k
            or any(not plain_container(part) or len(part) > MAX_N
                   for part in parts)):
        return fail("invalid_parts")
    if any(type(value) is not int for part in parts for value in part):
        return fail("invalid_value")
    values = [value for part in parts for value in part]
    outside = [value for value in values if not 1 <= value <= n]
    if outside:
        return fail("out_of_range", (min(outside),))
    seen: set[int] = set()
    duplicates: set[int] = set()
    for value in values:
        if value in seen:
            duplicates.add(value)
        seen.add(value)
    if duplicates:
        return fail("duplicate", (min(duplicates),))
    missing = set(range(1, n + 1)) - seen
    if missing:
        return fail("missing", (min(missing),))

    first: tuple[int, int, int] | None = None
    for part in parts:
        ordered = sorted(part)
        members = set(ordered)
        for i, x in enumerate(ordered):
            for y in ordered[i:]:
                z = x + y
                if z > n:
                    break
                triple = (x, y, z)
                if z in members and (first is None or triple < first):
                    first = triple
    if first is not None:
        return fail("sum", first)
    return SchurVerification(True, length=n)


class _Diagnostics(TypedDict):
    reason: str | None
    k: int | None
    values: list[int]
    lengths: list[int]


class _Score(TypedDict):
    is_valid: bool
    total_length: int
    outputs: _Diagnostics


def _invalid(reason: str, k: int | None = None, values: tuple[int, ...] = ()) -> _Score:
    return {
        "is_valid": False,
        "total_length": 0,
        "outputs": {"reason": reason, "k": k, "values": list(values), "lengths": []},
    }


def _score_partitions(solve: Callable[[int], object], *, serialize: bool) -> _Score:
    lengths: list[int] = []
    for k in _CLASS_COUNTS:
        try:
            output = solve(k)
        except BaseException as error:
            return _invalid(f"candidate_raised:{type(error).__name__}", k)
        if serialize:
            # Match the reference transport, which snapshots each call's return as JSON.
            try:
                output = json.loads(json.dumps(output, allow_nan=False))
            except (TypeError, ValueError, OverflowError, RecursionError):
                return _invalid("invalid_construction", k)
        if (type(output) is not list and type(output) is not tuple) or len(output) != 2:
            return _invalid("invalid_construction", k)
        n, parts = output
        verdict = verify_partition(parts, k=k, n=n)
        if verdict.reason is not None:
            return _invalid(verdict.reason, k, verdict.values)
        assert verdict.valid and verdict.length is not None
        lengths.append(verdict.length)
    return {
        "is_valid": True,
        "total_length": sum(lengths),
        "outputs": {"reason": None, "k": None, "values": [], "lengths": lengths},
    }


def evaluate(code: str) -> _Score:
    """Run the public search cases in the local cascade validator."""
    namespace: dict[str, object] = {"__name__": "_libreevolve_candidate"}
    try:
        exec(compile(code, "<candidate>", "exec"), namespace)  # noqa: S102
    except BaseException as error:
        return _invalid(f"candidate_load_failed:{type(error).__name__}")
    solve = namespace.get("solve")
    if not callable(solve):
        return _invalid("missing_solve")
    return _score_partitions(solve, serialize=True)


def reference_cases(root: str) -> list[int]:
    """Send only the public class counts to the candidate process."""
    return list(_CLASS_COUNTS)


def reference_score(root: str, cases: object, outputs: object) -> dict[str, object]:
    """Independently score the serialized constructions on every public case."""
    if (type(cases) is not list or len(cases) != len(_CLASS_COUNTS)
            or any(type(k) is not int for k in cases) or tuple(cases) != _CLASS_COUNTS):
        result = _invalid("unexpected_reference_cases")
    elif type(outputs) is not list or len(outputs) != len(_CLASS_COUNTS):
        result = _invalid("wrong_case_count")
    else:
        by_k = dict(zip(_CLASS_COUNTS, outputs, strict=True))
        result = _score_partitions(by_k.__getitem__, serialize=False)
    return {
        "is_valid": result["is_valid"],
        "score": result["total_length"],
        **result["outputs"],
    }
