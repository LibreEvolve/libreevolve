"""Exact Costas permutation verification with zero-based coordinates."""

from collections import Counter
from collections.abc import Sequence
from dataclasses import dataclass
from itertools import islice


@dataclass(frozen=True)
class CostasVerification:
    """Structural validity, collision penalty, and exact Costas verdict.

    A malformed candidate has no penalty (``None``) and cannot be certified.
    A structurally valid candidate can have collisions and fail certification.
    """

    valid: bool
    collision_penalty: int | None
    is_costas: bool


def verify_costas(permutation: object, order: int) -> CostasVerification:
    """Verify a permutation of ``0..order-1`` indexed by ``0..order-1``.

    ``order`` must be a positive plain integer. The candidate must be a
    sequence of exactly that many plain integers, each appearing once.
    A memoryview candidate must be one-dimensional.
    For each positive lag, signed vertical differences are compared. A
    vector appearing k times contributes k*(k-1)//2 unordered collision
    pairs to the penalty. A valid permutation is Costas exactly when this
    integer penalty is zero.
    """
    if type(order) is not int or order < 1:
        raise ValueError("order must be a positive integer")
    invalid = CostasVerification(False, None, False)
    if not isinstance(permutation, Sequence) or isinstance(permutation, (str, bytes)):
        return invalid
    try:
        if isinstance(permutation, memoryview) and permutation.ndim != 1:
            return invalid
        if len(permutation) != order:
            return invalid
        items = iter(permutation)
        values: list[int] = []
        for value in islice(items, order):
            if type(value) is not int or not 0 <= value < order:
                return invalid
            values.append(value)
        end = object()
        if len(values) != order or next(items, end) is not end:
            return invalid
    except (TypeError, ValueError, OverflowError, NotImplementedError):
        return invalid
    if len(set(values)) != order:
        return invalid

    penalty = 0
    for lag in range(1, order):
        counts = Counter(values[i + lag] - values[i] for i in range(order - lag))
        penalty += sum(count * (count - 1) // 2 for count in counts.values())
    return CostasVerification(True, penalty, penalty == 0)
