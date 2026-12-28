"""Independent, discrete checks of interval-overlap telemetry."""

from itertools import combinations, combinations_with_replacement

import pytest

from libreevolve.core.async_evaluator import interval_overlap_summary


def _oracle(intervals):
    # Integer endpoints make each occupied unit slice wholly active or inactive.
    occupied = [
        sum(start <= instant < finish for start, finish in intervals)
        for instant in range(
            min((start for start, _ in intervals), default=0),
            max((finish for _, finish in intervals), default=0),
        )
    ]
    union = sum(count > 0 for count in occupied)
    total = sum(finish - start for start, finish in intervals)
    pairs = sum(
        max(a_start, b_start) < min(a_finish, b_finish)
        for (a_start, a_finish), (b_start, b_finish) in combinations(intervals, 2)
    )
    return {
        "interval_count": len(intervals),
        "max_concurrency": max(occupied, default=0),
        "overlapping_pair_count": pairs,
        "interval_sum": total,
        "union_length": union,
        "compression_ratio": total / union if union else None,
    }


def _corpus():
    spans = [(start, finish) for start in range(4) for finish in range(start, 4)]
    for size in range(4):
        yield from combinations_with_replacement(spans, size)
    yield ((0, 5), (0, 5), (1, 4), (2, 2), (5, 6), (9, 11), (10, 10))
    yield ((-4, -1), (-1, 2), (4, 7), (5, 6), (6, 6))


def test_integer_interval_corpus_against_independent_oracle():
    for intervals in _corpus():
        expected = _oracle(intervals)
        # Exercise order invariance and translations on both sides of zero.
        orders = (intervals, intervals[::-1], intervals[1:] + intervals[:1])
        for order in orders:
            for offset in (-11, 0, 13):
                shifted = [(start + offset, finish + offset) for start, finish in order]
                actual = interval_overlap_summary(shifted)
                for key, value in expected.items():
                    assert actual[key] == value, (intervals, order, offset, key)


@pytest.mark.parametrize(
    ("interval", "message"),
    [
        ([], "tuple"),
        ([0, 1], "tuple"),
        ((), "tuple"),
        ((0,), "tuple"),
        ((0, 1, 2), "tuple"),
        (None, "tuple"),
        ((2, 1), "finishes before"),
        ((True, 1), "numbers"),
        ((0, False), "numbers"),
        (("0", 1), "numbers"),
        ((0, None), "numbers"),
        ((float("nan"), 1), "finite"),
        ((0, float("nan")), "finite"),
        ((float("-inf"), 1), "finite"),
        ((0, float("inf")), "finite"),
    ],
)
def test_invalid_intervals_are_rejected(interval, message):
    with pytest.raises(ValueError, match=rf"interval 1 .*{message}"):
        interval_overlap_summary([(0, 1), interval])
