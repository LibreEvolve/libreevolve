from fractions import Fraction
from itertools import combinations, permutations, product
from pathlib import Path

import pytest

from libreevolve.problems.benchmarks.graph_crossing import (
    count_layered_crossings,
    count_straight_line_crossings,
)


def test_roadmap_preserves_standalone_benchmark_descriptions():
    roadmap = (Path(__file__).resolve().parents[2] / 'docs' / 'roadmap.md').read_text(encoding='utf-8')
    benchmarks = roadmap.split('### 7. Math & Systems Benchmarks', 1)[1].split('### 8.', 1)[0]
    text = ' '.join(benchmarks.split())
    assert 'Exact graph crossing utilities count adjacent-layer inversions' in text
    assert 'models do not establish graph crossing-number optima' in text
    assert 'They do not include a runnable graph crossing task' in text
    assert 'offline three-tier storage simulator scores caller-supplied synthetic traces' in text
    assert 'it is not a registered example or a measurement of real devices' in text
    assert "exact rational 2D star-discrepancy utility supports up to 64 points" in text
    assert "a runnable low-discrepancy example is not yet bundled" in text
    assert 'standalone cache-policy simulator scores trusted policies against LRU' in text
    assert 'separate synthetic development and holdout splits' in text
    assert 'A registered cache benchmark and hardware timing remain unimplemented' in text
    assert 'standalone binary codebook verifier checks exact Hamming distances' in text
    assert 'optional constant weight; it is not a runnable benchmark example' in text
    assert 'standalone integer van der Waerden coloring verifier' in text
    assert 'it does not provide a registered benchmark or search' in text


def test_layered_permutations_against_brute_force():
    edges = [(0, 3), (0, 4), (1, 3), (1, 5), (2, 4), (2, 5)]
    for ordering in permutations((3, 4, 5)):
        positions = {vertex: i for i, vertex in enumerate(ordering)}
        expected = sum(
            (a - c) * (positions[b] - positions[d]) < 0
            for (a, b), (c, d) in combinations(edges, 2)
        )
        assert count_layered_crossings([(0, 1, 2), ordering], edges) == expected


def test_layers_shared_endpoints_and_independent_gaps():
    layers = [[0, 1], [2, 3], [4, 5]]
    edges = [(0, 3), (0, 2), (1, 2), (2, 5), (3, 4)]
    assert count_layered_crossings(layers, edges) == 2
    assert count_layered_crossings(layers, [(3, 0), (2, 1)]) == 1


@pytest.mark.parametrize('layers,edges', [
    ([[0], [1]], [(0, 2)]),
    ([[0], [1], [2]], [(0, 2)]),
    ([[0, 0], [1]], [(0, 1)]),
    ([[0, 1]], [(0, 1)]),
    ([[0], [1]], [(0, 1), (1, 0)]),
])
def test_invalid_layered_inputs(layers, edges):
    with pytest.raises(ValueError):
        count_layered_crossings(layers, edges)


@pytest.mark.parametrize('points,edges,expected', [
    ([(5, 0), (9, -8), (9, 7), (-7, -9), (8, -1), (11, -3)], list(product(range(3), range(3, 6))), 1),
    ([(11, -1), (-8, -12), (-7, 3), (-2, 0), (3, -2)], list(combinations(range(5), 2)), 1),
    ([(2, 4), (8, -4), (12, -3), (-7, 10), (5, 9), (-5, -8), (5, 10), (-8, -11)], list(product(range(4), range(4, 8))), 4),
])
def test_explicit_complete_graph_drawings(points, edges, expected):
    assert count_straight_line_crossings(dict(enumerate(points)), edges) == expected


def test_rational_and_shared_endpoints():
    points = {'a': (0, 0), 'b': (1, 1), 'c': (0, Fraction(1, 2)), 'd': (1, Fraction(1, 2)), 'e': (2, 2)}
    assert count_straight_line_crossings(points, [('a', 'b'), ('c', 'd')]) == 1
    assert count_straight_line_crossings({'a': (0, 0), 'b': (1, 1), 'c': (0, 1)}, [('a', 'b'), ('a', 'c')]) == 0


@pytest.mark.parametrize('points,edges', [
    ({0: (0, 0)}, [(0, 1)]),
    ({0: (0, 0), 1: (0, 0)}, []),
    ({0: (0, 0), 1: (2, 0), 2: (1, 0)}, [(0, 1)]),
    ({0: (0, 0), 1: (2, 0), 2: (1, 0), 3: (3, 0)}, [(0, 1), (2, 3)]),
    ({0: (0, 0), 1: (1, 0)}, [(0, 1), (1, 0)]),
    ({0: (0.0, 0), 1: (1, 1)}, [(0, 1)]),
    ({0: (0, 0)}, [(0, 0)]),
])
def test_invalid_straight_line_drawings(points, edges):
    with pytest.raises(ValueError):
        count_straight_line_crossings(points, edges)


def test_collinear_edges_meeting_only_at_shared_endpoint_are_valid():
    points = {0: (-1, 0), 1: (0, 0), 2: (1, 0)}
    assert count_straight_line_crossings(points, [(0, 1), (1, 2)]) == 0


def test_crossings_count_edge_pairs_at_a_common_interior_point():
    points = {0: (-1, 0), 1: (1, 0), 2: (0, -1), 3: (0, 1), 4: (-1, -1), 5: (1, 1)}
    assert count_straight_line_crossings(points, [(0, 1), (2, 3), (4, 5)]) == 3


def test_same_edges_have_different_layered_and_straight_line_counts():
    edges = [(0, 3), (1, 2)]
    assert count_layered_crossings([[0, 1], [2, 3]], edges) == 1
    assert count_straight_line_crossings({0: (0, 0), 1: (0, 1), 2: (1, 1), 3: (1, 0)}, edges) == 0
