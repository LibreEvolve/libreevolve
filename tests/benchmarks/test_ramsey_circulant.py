"""Offline checks for bounded circulant Ramsey colorings."""

from itertools import combinations

import pytest

from libreevolve.problems.benchmarks.ramsey_numbers.circulant import (
    circulant_coloring,
    iter_symmetric_distance_choices,
)
from libreevolve.problems.benchmarks.ramsey_numbers.validate import verify


def test_odd_and_even_constructions_are_symmetric_with_zero_diagonal():
    for n, distances in ((5, (1, 4)), (8, (1, 7, 4))):
        matrix = circulant_coloring(n, distances)
        assert len(matrix) == n
        assert all(matrix[i][i] == 0 for i in range(n))
        assert all(matrix[i][j] == matrix[j][i] for i in range(n) for j in range(n))


@pytest.mark.parametrize("n,distances", [(5, (1,)), (8, (0,)), (8, (8,)), (8, (1, 1)), (8, (True, 7)), (8, (1, 2))])
def test_rejects_invalid_distances(n, distances):
    with pytest.raises(ValueError):
        circulant_coloring(n, distances)


def test_enumeration_is_bounded_and_unique_including_even_midpoint_once():
    choices = list(iter_symmetric_distance_choices(8, max_choices=100))
    assert len(choices) == len(set(choices)) == 16
    assert (4,) in choices
    assert choices.count((4,)) == 1
    assert all(
        all(d in choice for d in (1, 7)) or not any(d in choice for d in (1, 7))
        for choice in choices
    )
    assert len(list(iter_symmetric_distance_choices(8, max_choices=3))) == 3


def test_five_and_eight_vertex_known_witnesses_verify():
    five = circulant_coloring(5, (1, 4))
    eight = circulant_coloring(8, (1, 4, 7))
    assert verify(five, 3, 3).is_valid
    assert verify(five, 3, 3).score == 5
    assert verify(eight, 3, 4).is_valid
    assert verify(eight, 3, 4).score == 8
    assert all(
        verify(circulant_coloring(n, choice), red, blue).is_valid
        for n, choice, red, blue in ((5, (1, 4), 3, 3), (8, (1, 4, 7), 3, 4))
    )


def test_enumeration_zero_limit_yields_no_choices():
    assert list(iter_symmetric_distance_choices(5, max_choices=0)) == []


@pytest.mark.parametrize("n", [0, 65, True, 8.0])
def test_construction_and_enumeration_reject_invalid_vertex_counts(n):
    with pytest.raises(ValueError):
        circulant_coloring(n, ())
    with pytest.raises(ValueError):
        list(iter_symmetric_distance_choices(n))


@pytest.mark.parametrize("limit", [-1, True, 1.0, 257])
def test_enumeration_rejects_invalid_choice_limits(limit):
    with pytest.raises(ValueError):
        list(iter_symmetric_distance_choices(8, max_choices=limit))
