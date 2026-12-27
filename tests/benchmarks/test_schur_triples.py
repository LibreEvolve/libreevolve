"""Offline checks for exact Schur partition verification."""

import itertools

import pytest

from libreevolve.problems.benchmarks.schur_triples import MAX_N, verify_partition


WITNESS = [[1, 4, 10, 13], [2, 3, 11, 12], [5, 6, 7, 8, 9]]


def test_thirteen_and_reordering() -> None:
    for parts in itertools.permutations(WITNESS):
        result = verify_partition([list(reversed(p)) for p in parts], k=3, n=13)
        assert result.valid and result.length == 13
        assert result.reason is None and result.values == ()


@pytest.mark.parametrize("k", [3, 4, 5])
def test_shorter_constructions_are_useful(k: int) -> None:
    result = verify_partition([[1], [2], [3]] + [[] for _ in range(k - 3)], k=k, n=3)
    assert result.valid and result.length == 3


def test_doubling_and_stable_triple() -> None:
    parts = [[1, 2], [3], []]
    for reordered in itertools.permutations(parts):
        result = verify_partition(reordered, k=3, n=3)
        assert not result.valid and result.reason == "sum"
        assert result.values == (1, 1, 2) and result.length is None


def test_distinct_summands_are_checked() -> None:
    result = verify_partition([[1, 3, 4], [2], []], k=3, n=4)
    assert result.reason == "sum" and result.values == (1, 3, 4)


def test_gap_and_duplicates() -> None:
    gap = verify_partition([[1], [3], []], k=3, n=3)
    assert gap.reason == "missing" and gap.values == (2,)
    for parts in ([[1, 1], [2], [3]], [[1], [2, 1], [3]]):
        result = verify_partition(parts, k=3, n=3)
        assert result.reason == "duplicate" and result.values == (1,)


def test_stable_failure_under_reordering() -> None:
    for parts in itertools.permutations([[1, 2, 3], [4, 5, 6], []]):
        result = verify_partition(parts, k=3, n=6)
        assert result.reason == "sum" and result.values == (1, 1, 2)


@pytest.mark.parametrize("parts,k,n,reason", [
    ([[1], [2], [3]], True, 3, "invalid_k"),
    ([[1], [2], [3]], 2, 3, "invalid_k"),
    ([[1], [2], [3]], 3, True, "invalid_n"),
    ([[1], [2], [3]], 3, 0, "invalid_n"),
    ([[1], [2], [3]], 3, MAX_N + 1, "invalid_n"),
    ([[1], [2]], 3, 3, "invalid_parts"),
    ([[1] * (MAX_N + 1), [], []], 3, 3, "invalid_parts"),
    ("123", 3, 3, "invalid_parts"),
    ([[1], [2], iter([3])], 3, 3, "invalid_parts"),
    ([[True], [2], [3]], 3, 3, "invalid_value"),
    ([[1.0], [2], [3]], 3, 3, "invalid_value"),
    ([[0], [2], [3]], 3, 3, "out_of_range"),
    ([[1], [2], [4]], 3, 3, "out_of_range"),
])
def test_invalid_inputs(parts: object, k: object, n: object, reason: str) -> None:
    result = verify_partition(parts, k=k, n=n)
    assert not result.valid and result.reason == reason and result.length is None


def test_input_is_not_mutated() -> None:
    parts = [[2, 1], [3], []]
    verify_partition(parts, k=3, n=3)
    assert parts == [[2, 1], [3], []]


@pytest.mark.parametrize("container", [list, tuple])
@pytest.mark.parametrize("outer", [False, True])
def test_rejects_changing_iterators(container: type, outer: bool) -> None:
    class Changing(container):
        passes = 0

        def __iter__(self):
            self.passes += 1
            # Hide the double from the sum check after coverage passes.
            if self.passes > (3 if outer else 2):
                return iter(())
            return super().__iter__()

    changing = Changing([[1, 2], [], []] if outer else [1, 2])
    parts = changing if outer else [changing, [], []]
    result = verify_partition(parts, k=3, n=2)
    assert not result.valid and result.reason == "invalid_parts"
    assert changing.passes == 0
