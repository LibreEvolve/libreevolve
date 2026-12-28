"""Metamorphic checks for the eight symmetries of permutation plots."""

from itertools import combinations

import pytest

from libreevolve.problems.benchmarks.costas import verify_costas


# Powers of 2 modulo 11 and 13, shifted into zero-based coordinates.
WELCH_10 = tuple(pow(2, x, 11) - 1 for x in range(10))
WELCH_12 = tuple(pow(2, x, 13) - 1 for x in range(12))
ASYMMETRIC = (3, 0, 8, 1, 6, 9, 2, 7, 4, 5)


def symmetries(permutation):
    """Reflect each axis, with and without exchanging the axes."""
    edge = len(permutation) - 1
    points = list(enumerate(permutation))
    for exchange in (False, True):
        for reflect_x in (False, True):
            for reflect_y in (False, True):
                transformed = []
                for x, y in points:
                    if exchange:
                        x, y = y, x
                    transformed.append((edge - x if reflect_x else x,
                                        edge - y if reflect_y else y))
                yield tuple(y for x, y in sorted(transformed))


def direct_collision_count(permutation):
    """Compare pairs of point-pair vectors, oriented toward increasing x.

    Reorienting by x is essential after exchanging axes: a vector whose
    vertical component was negative then points in the opposite direction.
    """
    points = list(enumerate(permutation))
    vectors = []
    for first, second in combinations(points, 2):
        left, right = sorted((first, second))
        vectors.append((right[0] - left[0], right[1] - left[1]))
    return sum(a == b for a, b in combinations(vectors, 2))


@pytest.mark.parametrize(
    ("permutation", "known_penalty"),
    [
        (WELCH_10, 0),
        (WELCH_12, 0),
        (tuple(range(12)), 220),
        (ASYMMETRIC, None),
    ],
    ids=["welch-10", "welch-12", "dense-identity", "asymmetric"],
)
def test_all_plot_symmetries_preserve_certificate(permutation, known_penalty):
    expected = direct_collision_count(permutation)
    if known_penalty is not None:
        assert expected == known_penalty
    original = verify_costas(permutation, len(permutation))
    assert (original.valid, original.collision_penalty, original.is_costas) == (
        True, expected, expected == 0,
    )
    for transformed in symmetries(permutation):
        assert sorted(transformed) == list(range(len(permutation)))
        assert direct_collision_count(transformed) == expected
        result = verify_costas(transformed, len(permutation))
        assert (result.valid, result.collision_penalty, result.is_costas) == (
            True, expected, expected == 0,
        )


def test_asymmetric_plot_has_eight_distinct_transforms():
    assert len(set(symmetries(ASYMMETRIC))) == 8


def test_swap_changes_the_penalty():
    changed = list(WELCH_10)
    changed[0], changed[1] = changed[1], changed[0]
    original_penalty = direct_collision_count(WELCH_10)
    changed_penalty = direct_collision_count(changed)
    assert original_penalty == 0
    assert changed_penalty > original_penalty
    result = verify_costas(changed, len(changed))
    assert (result.valid, result.collision_penalty, result.is_costas) == (
        True, changed_penalty, False,
    )
    for transformed in symmetries(changed):
        result = verify_costas(transformed, len(changed))
        assert (result.valid, result.collision_penalty, result.is_costas) == (
            True, changed_penalty, False,
        )
