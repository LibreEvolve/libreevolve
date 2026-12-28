"""Exact verification of finite binary codebooks, without a search algorithm.

Words are unsigned integers; bit positions above ``n`` are forbidden. Inputs
are limited to lists or tuples of at most MAX_CODEWORDS words of at most
MAX_WORD_WIDTH bits, bounding both storage and the quadratic pairwise check.
A valid result's exact rational score is cardinality plus a distance-slack
fraction strictly below one. Thus no tie-break can outweigh one extra word.
This verifies a supplied construction and makes no optimality claim.
"""
from __future__ import annotations

from dataclasses import dataclass
from fractions import Fraction

MAX_WORD_WIDTH = 256
MAX_CODEWORDS = 4096


@dataclass(frozen=True)
class CodebookVerification:
    """Verification result; pair indices refer to the supplied order.

    Empty and singleton codebooks have no pairwise minimum (None), pass the
    distance constraint vacuously, and receive no slack bonus. For malformed
    inputs the minimum is None; a duplicate identifies its first repeated pair.
    For a distance failure, failing_pair is the lexicographically first pair
    below the requested distance, even if a later pair has a smaller distance.
    Invalid codebooks never receive a score.
    """

    valid: bool
    minimum_distance: int | None
    failing_pair: tuple[int, int] | None
    score: Fraction | None
    issue: str | None


def verify_codebook(
    words: list[int] | tuple[int, ...],
    *,
    n: int,
    d: int,
    weight: int | None = None,
) -> CodebookVerification:
    """Verify uniqueness, optional weight, and all pairwise distances.

    ``n`` is in 1..MAX_WORD_WIDTH; ``d`` and optional ``weight`` are in
    0..n. Booleans are not accepted as integers. Invalid inputs return a
    diagnostic result rather than a score. The slack bonus for two or more
    valid words is (minimum_distance - d) / (n + 1).
    """
    def invalid(issue: str, pair: tuple[int, int] | None = None) -> CodebookVerification:
        return CodebookVerification(False, None, pair, None, issue)

    if type(n) is not int or not 1 <= n <= MAX_WORD_WIDTH:
        return invalid("word width is outside the allowed range")
    if type(d) is not int or not 0 <= d <= n:
        return invalid("distance is outside the allowed range")
    if weight is not None and (type(weight) is not int or not 0 <= weight <= n):
        return invalid("weight is outside the allowed range")
    if not isinstance(words, (list, tuple)) or len(words) > MAX_CODEWORDS:
        return invalid("codebook must be a bounded list or tuple")

    seen: dict[int, int] = {}
    for i, word in enumerate(words):
        if type(word) is not int or word < 0 or word.bit_length() > n:
            return invalid(f"word {i} is not an unsigned {n}-bit integer")
        if weight is not None and word.bit_count() != weight:
            return invalid(f"word {i} has the wrong weight")
        if word in seen:
            return invalid("duplicate word", (seen[word], i))
        seen[word] = i

    minimum: int | None = None
    failing_pair: tuple[int, int] | None = None
    for i in range(len(words)):
        for j in range(i + 1, len(words)):
            distance = (words[i] ^ words[j]).bit_count()
            if minimum is None or distance < minimum:
                minimum = distance
            if distance < d and failing_pair is None:
                failing_pair = (i, j)
    if failing_pair is not None:
        return CodebookVerification(False, minimum, failing_pair, None, "distance below target")
    bonus = Fraction(minimum - d, n + 1) if minimum is not None else Fraction(0)
    return CodebookVerification(True, minimum, None, len(words) + bonus, None)
