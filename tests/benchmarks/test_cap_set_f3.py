"""Offline checks for exact cap-set verification."""
from itertools import combinations, product
from random import Random

import pytest

from libreevolve.problems.benchmarks.cap_set_f3 import verify_cap_set


WITNESS = [
    (0, 0, 0, 0), (0, 0, 2, 0), (0, 0, 2, 2), (0, 1, 0, 1),
    (0, 1, 0, 2), (0, 1, 2, 1), (1, 0, 0, 2), (1, 0, 2, 0),
    (1, 1, 0, 0), (1, 1, 0, 1), (1, 1, 1, 1), (1, 2, 1, 1),
    (1, 2, 2, 1), (1, 2, 2, 2), (2, 0, 0, 0), (2, 0, 0, 2),
    (2, 0, 2, 2), (2, 2, 0, 1), (2, 2, 2, 0), (2, 2, 2, 1),
]


def direct_triples(points):
    return [triple for triple in combinations(sorted(points), 3)
            if all(sum(axis) % 3 == 0 for axis in zip(*triple))]


def test_twenty_point_witness():
    assert len(WITNESS) == 20 and not direct_triples(WITNESS)
    result = verify_cap_set(WITNESS, 4)
    assert result.valid and result.size == 20 and result.offending_triple is None


def test_wrapped_progression_and_determinism():
    points = [(2, 1, 0, 2), (0, 2, 1, 0), (1, 0, 2, 1)]
    first = verify_cap_set(points, 4)
    assert not first.valid and first.size is None
    assert first.offending_triple == tuple(sorted(points))
    assert verify_cap_set(list(reversed(points)), 4) == first


def test_duplicate_rejected_before_checking_progressions():
    points = [(0, 0, 0, 0), (1, 0, 0, 0), (2, 0, 0, 0), (0, 0, 0, 0)]
    result = verify_cap_set(points, 4)
    assert not result.valid and result.size is None and result.offending_triple is None
    assert 'duplicate' in result.issues[0]


@pytest.mark.parametrize('points, dimension', [
    ([], 3), ([], 7), ([], True), ([], 4.0),
    ('bad', 4), ([None], 4), (['0120'], 4), ([[0, 1, 2]], 4),
    ([[0, 1, 2, 3]], 4), ([[0, 1, 2, -1]], 4),
    ([[0, 1, 2, True]], 4), ([[0, 1, 2, 1.0]], 4),
    ([[0, 1, 2, '1']], 4),
])
def test_malformed_input_rejected(points, dimension):
    result = verify_cap_set(points, dimension)
    assert not result.valid and result.size is None and result.offending_triple is None
    assert result.issues


def test_ambient_bound_precedes_point_processing():
    result = verify_cap_set([None] * 82, 4)
    assert not result.valid and '81' in result.issues[0]


@pytest.mark.parametrize('dimension', [4, 5, 6])
def test_seeded_subsets_agree_with_direct_enumeration(dimension):
    rng = Random(104 + dimension)
    space = list(product(range(3), repeat=dimension))
    for size in range(13):
        for _ in range(8):
            points = rng.sample(space, size)
            triples = direct_triples(points)
            result = verify_cap_set(points, dimension)
            assert result.valid == (not triples)
            if triples:
                assert result.size is None
                assert result.offending_triple == triples[0]
                rng.shuffle(points)
                assert verify_cap_set(points, dimension) == result
            else:
                assert result.size == size and result.offending_triple is None
