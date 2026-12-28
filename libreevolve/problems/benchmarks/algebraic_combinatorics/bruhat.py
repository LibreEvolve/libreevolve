"""Exact, bounded strong Bruhat intervals in the symmetric group.

Permutations use one-line notation with entries 1 through n. Simple reflection
s_i (1 <= i < n) swaps positions i and i+1; words act from left to right.
The rank matrix has R[p-1][q-1] = #{i <= p: w(i) <= q}; u <= v
exactly when every entry of R(u) is at least the corresponding entry of R(v).

Enumeration scans S_n, so it is intended only for small groups. The work cap
counts n*n units per rank matrix or rank comparison, and n units per generated
permutation. The same budget is shared by enumeration and cube verification.
Exhaustion raises WorkLimitExceeded rather than returning a partial answer.
"""

from collections.abc import Iterable, Mapping, Sequence
from itertools import permutations

Permutation = tuple[int, ...]
DEFAULT_MAX_WORK = 1_000_000


class WorkLimitExceeded(RuntimeError):
    """The exact computation exceeded its specified work budget."""


class _Budget:
    def __init__(self, maximum: int) -> None:
        if type(maximum) is not int or maximum < 1:
            raise ValueError("max_work must be a positive integer")
        self.remaining = maximum

    def charge(self, amount: int) -> None:
        if amount > self.remaining:
            raise WorkLimitExceeded("Bruhat work limit exceeded")
        self.remaining -= amount


def _permutation(values: Sequence[int]) -> Permutation:
    try:
        result = tuple(values)
    except TypeError as exc:
        raise ValueError("expected a permutation") from exc
    n = len(result)
    if not n or any(type(x) is not int for x in result) or set(result) != set(range(1, n + 1)):
        raise ValueError("expected a permutation of 1 through n, with n positive")
    return result


def _endpoints(lower: Sequence[int], upper: Sequence[int]) -> tuple[Permutation, Permutation]:
    lo, hi = _permutation(lower), _permutation(upper)
    if len(lo) != len(hi):
        raise ValueError("endpoints must have the same size")
    return lo, hi


def decode_word(n: int, word: Iterable[int]) -> Permutation:
    """Apply one-based adjacent position swaps from left to right to identity."""
    if type(n) is not int or n < 1:
        raise ValueError("n must be a positive integer")
    result = list(range(1, n + 1))
    for reflection in word:
        if type(reflection) is not int or not 1 <= reflection < n:
            raise ValueError("reflection must be an integer between 1 and n-1")
        i = reflection - 1
        result[i], result[i + 1] = result[i + 1], result[i]
    return tuple(result)


def _ranks(permutation: Permutation) -> tuple[tuple[int, ...], ...]:
    n = len(permutation)
    counts = [0] * n
    rows = []
    for value in permutation:
        for q in range(value - 1, n):
            counts[q] += 1
        rows.append(tuple(counts))
    return tuple(rows)


def rank_matrix(permutation: Sequence[int]) -> tuple[tuple[int, ...], ...]:
    """Return the northwest rank matrix of a one-line permutation."""
    return _ranks(_permutation(permutation))


def _leq(left: tuple[tuple[int, ...], ...], right: tuple[tuple[int, ...], ...]) -> bool:
    return all(a >= b for row_a, row_b in zip(left, right) for a, b in zip(row_a, row_b))


def bruhat_leq(lower: Sequence[int], upper: Sequence[int]) -> bool:
    """Compare two equal-size permutations in strong Bruhat order."""
    lo, hi = _endpoints(lower, upper)
    return _leq(_ranks(lo), _ranks(hi))


def _interval(lo: Permutation, hi: Permutation, budget: _Budget) -> tuple[Permutation, ...]:
    n = len(lo)
    cost = n * n
    budget.charge(3 * cost)
    lo_ranks, hi_ranks = _ranks(lo), _ranks(hi)
    if not _leq(lo_ranks, hi_ranks):
        return ()
    result = []
    for candidate in permutations(range(1, n + 1)):
        budget.charge(n + 3 * cost)
        ranks = _ranks(candidate)
        if _leq(lo_ranks, ranks) and _leq(ranks, hi_ranks):
            result.append(candidate)
    return tuple(result)


def interval(lower: Sequence[int], upper: Sequence[int], *, max_work: int = DEFAULT_MAX_WORK) -> tuple[Permutation, ...]:
    """Enumerate [lower, upper] in lexicographic order, or () if incomparable."""
    lo, hi = _endpoints(lower, upper)
    return _interval(lo, hi, _Budget(max_work))


def verify_boolean_interval(
    lower: Sequence[int], upper: Sequence[int], vertices: Mapping[int, Sequence[int]], *,
    max_work: int = DEFAULT_MAX_WORK,
) -> bool:
    """Check a claimed cube isomorphism, with bit masks as cube vertices.

    Keys must be all masks from 0 to 2**d-1. The map must biject onto the
    entire interval and preserve and reflect order for every pair of masks.
    Invalid permutations raise ValueError; a non-isomorphism returns False.
    """
    lo, hi = _endpoints(lower, upper)
    budget = _Budget(max_work)
    elements = _interval(lo, hi, budget)
    size = len(elements)
    if not size or size & (size - 1) or len(vertices) != size:
        return False
    if any(type(key) is not int or not 0 <= key < size for key in vertices):
        return False
    mapped = tuple(_permutation(vertices[i]) for i in range(size))
    if any(len(p) != len(lo) for p in mapped):
        raise ValueError("vertices must have the same size as the endpoints")
    if len(set(mapped)) != size or set(mapped) != set(elements):
        return False
    n = len(lo)
    budget.charge(size * n * n)
    ranks = tuple(_ranks(p) for p in mapped)
    for a in range(size):
        for b in range(size):
            budget.charge(n * n)
            if _leq(ranks[a], ranks[b]) != (a & b == a):
                return False
    return True
