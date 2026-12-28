"""Independent exact verification of Golomb rulers and LABS sequences.

Invalid inputs raise ValueError. Both problems require at least two entries;
for LABS this also ensures positive energy (the last correlation is ±1).
"""

from dataclasses import dataclass
from fractions import Fraction
from typing import Iterable


@dataclass(frozen=True)
class GolombVerification:
    length: int
    objective: int


@dataclass(frozen=True)
class LabsVerification:
    correlations: tuple[int, ...]  # Positive lags, in increasing order.
    energy: int
    merit_factor: Fraction


def _integers(values: Iterable[int], name: str) -> tuple[int, ...]:
    try:
        items = tuple(values)
    except TypeError as exc:
        raise ValueError(f"{name} must be an iterable of integers") from exc
    if any(type(value) is not int for value in items):
        raise ValueError(f"{name} must contain only integers (not bools)")
    return items


def verify_golomb_ruler(marks: Iterable[int], order: int) -> GolombVerification:
    """Check the requested order and distinct distances; maximize -length."""
    if type(order) is not int or order < 2:
        raise ValueError("order must be an integer of at least two")
    values = _integers(marks, "marks")
    if len(values) != order:
        raise ValueError("number of marks must match order")
    if values[0] != 0 or any(a >= b for a, b in zip(values, values[1:])):
        raise ValueError("marks must start at zero and strictly increase")
    differences: set[int] = set()
    for i, mark in enumerate(values):
        for earlier in values[:i]:
            difference = mark - earlier
            if difference in differences:
                raise ValueError("pairwise differences must be unique")
            differences.add(difference)
    length = values[-1]
    return GolombVerification(length=length, objective=-length)


def verify_labs_sequence(seq: Iterable[int]) -> LabsVerification:
    """Calculate aperiodic correlations, energy and exact merit factor."""
    values = _integers(seq, "sequence")
    n = len(values)
    if n < 2:
        raise ValueError("sequence must have at least two signs")
    if any(value not in (-1, 1) for value in values):
        raise ValueError("sequence entries must be -1 or 1")
    correlations = tuple(
        sum(values[i] * values[i + k] for i in range(n - k))
        for k in range(1, n)
    )
    energy = sum(c * c for c in correlations)
    return LabsVerification(correlations, energy, Fraction(n * n, 2 * energy))
