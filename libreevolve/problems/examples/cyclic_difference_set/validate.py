"""Independent exact scoring of public cyclic difference set candidates."""

from __future__ import annotations

from typing import TypedDict


class DifferenceSetScore(TypedDict):
    """Structural validity and exactness are deliberately separate."""

    is_valid: bool
    exact_lambda_match: int
    negative_l1_deviation: int | None
    reason: str | None


_PARAMETERS = frozenset({(7, 3, 1), (13, 4, 1), (21, 5, 1), (31, 6, 1), (73, 9, 1)})


def _invalid(reason: str) -> DifferenceSetScore:
    return {
        "is_valid": False,
        "exact_lambda_match": 0,
        "negative_l1_deviation": None,
        "reason": reason,
    }


def score_difference_set(v: int, k: int, lam: int, elements: object) -> DifferenceSetScore:
    """Score a supplied list without executing candidate code.

    A structurally valid near miss earns a negative deviation, but only an
    exact match certifies the difference set. Malformed inputs are not scored.
    """
    if any(type(value) is not int for value in (v, k, lam)) or (v, k, lam) not in _PARAMETERS:
        return _invalid("unsupported_parameters")
    if type(elements) is not list or len(elements) != k:
        return _invalid("wrong_cardinality")
    if any(type(value) is not int or not 0 <= value < v for value in elements):
        return _invalid("invalid_element")
    if len(set(elements)) != k:
        return _invalid("duplicate_element")

    counts = [0] * v
    for i, left in enumerate(elements):
        for j, right in enumerate(elements):
            if i != j:
                counts[(left - right) % v] += 1
    deviation = sum(abs(count - lam) for count in counts[1:])
    return {
        "is_valid": True,
        "exact_lambda_match": int(deviation == 0),
        "negative_l1_deviation": -deviation,
        "reason": None if deviation == 0 else "non_uniform_differences",
    }
