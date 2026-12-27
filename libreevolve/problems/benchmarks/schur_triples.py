"""Exact, bounded verification of Schur sum-free partitions.

The literature targets for three, four and five classes are 13, 44 and
160. They are goals, not minimum lengths or claims of optimality. This
checker verifies only the supplied partition; it does not construct one.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TypeGuard

# An explicit resource bound, independent of the target lengths.
MAX_N = 4096
TARGET_LENGTHS = {3: 13, 4: 44, 5: 160}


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
