"""Offline tests for integer arithmetic progression coloring verification."""

import pytest

from libreevolve.problems.benchmarks.van_der_waerden import verify_coloring


def test_classic_eight_term_witness_avoids_triples():
    result = verify_coloring([0, 0, 1, 1, 0, 0, 1, 1], 2, 3, 8)
    assert result.valid
    assert result.length == 8
    assert result.progression is None


@pytest.mark.parametrize("colors,k", [(2, 4), (2, 5), (3, 3)])
def test_supported_instances_accept_short_prefix(colors, k):
    result = verify_coloring([0, 1], colors, k, 2)
    assert result.valid and result.length == 2


def test_violation_ending_at_last_index():
    result = verify_coloring([0, 1, 1, 1, 1], 2, 4, 5)
    assert not result.valid
    assert result.length is None
    assert result.progression == (2, 1, 1)


def test_nonunit_difference_and_deterministic_first_violation():
    result = verify_coloring([0, 1, 0, 1, 0, 1, 0], 2, 4, 7)
    assert not result.valid
    assert result.progression == (1, 2, 0)


@pytest.mark.parametrize("coloring", [[0, 2], [0, -1], [0, True], [0, 1.0], [0, '1']])
def test_invalid_alphabet_is_rejected(coloring):
    with pytest.raises(ValueError):
        verify_coloring(coloring, 2, 4, 2)


@pytest.mark.parametrize(
    "coloring, colors, k, length",
    [
        ([0], 4, 3, 1), ([0], 3, 4, 1), ([0], True, 3, 1),
        ([0], 2, 3.0, 1), ([0], 2, 3, True), ([0], 2, 3, 0),
        ([0], 2, 3, 2), ([0, 1], 2, 3, 1), ([], 2, 3, 1),
        ('01', 2, 3, 2), ({1: 0, 2: 1}, 2, 3, 2),
    ],
)
def test_malformed_instance_or_noncontiguous_length_is_rejected(coloring, colors, k, length):
    with pytest.raises(ValueError):
        verify_coloring(coloring, colors, k, length)


def test_validation_precedes_progression_detection():
    with pytest.raises(ValueError):
        verify_coloring([0, 0, 0, 0, 2], 2, 4, 5)


@pytest.mark.parametrize("colors,k,length", [(2, 4, 34), (2, 5, 177), (3, 3, 26)])
def test_target_lengths_detect_obvious_violation(colors, k, length):
    result = verify_coloring([0] * length, colors, k, length)
    assert result.progression == (1, 1, 0)


def test_small_colorings_against_independent_combination_enumeration():
    from itertools import combinations, product

    for colors, k in ((2, 3), (2, 4), (2, 5), (3, 3)):
        for coloring in product(range(colors), repeat=6):
            conflicts = [
                positions
                for positions in combinations(range(6), k)
                if len({b - a for a, b in zip(positions, positions[1:])}) == 1
                and len({coloring[i] for i in positions}) == 1
            ]
            result = verify_coloring(coloring, colors, k, 6)
            assert result.valid == (not conflicts)
            if not result.valid:
                start, step, color = result.progression
                assert tuple(start - 1 + i * step for i in range(k)) in conflicts
                assert coloring[start - 1] == color
