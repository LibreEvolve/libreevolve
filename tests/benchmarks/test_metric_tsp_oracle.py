"""Independent checks of the bounded exact metric tour oracle."""

from fractions import Fraction
from itertools import permutations, product

import pytest

from libreevolve.problems.benchmarks.tcs_hardness.metric_tsp import (
    MAX_EDGES,
    MAX_VERTICES,
    MetricTSPInputError,
    solve_metric_tsp,
)


def exhaustive(metric):
    n = len(metric)
    candidates = ((sum((metric[a][b] for a, b in zip(tour, tour[1:])), Fraction()), tour)
                  for tail in permutations(range(1, n))
                  for tour in [(0, *tail, 0)])
    return min(candidates)


@pytest.mark.parametrize("n,edges", [
    (2, [(0, 1)]),
    (3, [(0, 1, 8), (0, 1, '1/2'), (1, 2, 1), (0, 2, 5)]),
    (4, [(0, 1, 1), (1, 2, 2), (2, 3, 1), (3, 0, 3), (0, 2, 7)]),
    (5, [(0, 1, 1), (1, 2, 1), (2, 3, 1), (3, 4, 1), (4, 0, 1)]),
])
def test_matches_exhaustive_and_metric_laws(n, edges):
    result = solve_metric_tsp(n, edges)
    assert (result.cost, result.tour) == exhaustive(result.distances)
    for i, j, k in product(range(n), repeat=3):
        assert result.distances[i][j] == result.distances[j][i]
        assert result.distances[i][k] <= result.distances[i][j] + result.distances[j][k]
        assert (result.distances[i][j] == 0) == (i == j)


def test_parallel_identity_indirect_paths_and_perturbation():
    edges = [(0, 1, 8), (0, 1, '1/2'), (1, 2, 1), (0, 2, 5)]
    result = solve_metric_tsp(3, edges)
    assert result.edges == ((0, 1, Fraction(8)), (0, 1, Fraction(1, 2)),
                            (1, 2, Fraction(1)), (0, 2, Fraction(5)))
    assert result.distances[0][2] == Fraction(3, 2)
    assert result.cost == 3
    edges[1] = (0, 1, 2)
    changed = solve_metric_tsp(3, edges)
    assert changed.cost == 6
    assert (changed.cost, changed.tour) == exhaustive(changed.distances)
    assert result.edges[1][2] == Fraction(1, 2)


def test_rationals_and_tie_rule():
    result = solve_metric_tsp(3, [(0, 1, 0.1), (1, 2, Fraction(1, 3)), (0, 2, ' 1/2 ')])
    assert result.edges[0][2] == Fraction(0.1)
    assert result.tour == (0, 1, 2, 0)


@pytest.mark.parametrize('n,edges', [
    (0, [(0, 1)]), (1, [(0, 0)]), (True, [(0, 1)]),
    (MAX_VERTICES + 1, [(0, 1)]), (2, []), (3, [(0, 1)]),
    (2, [(0, 1)] * (MAX_EDGES + 1)), (2, [(0, 2)]),
    (2, [(-1, 1)]), (2, [(0, 0)]), (2, [(True, 1)]),
    (2, [(0, 1, 0)]), (2, [(0, 1, -1)]), (2, [(0, 1, True)]),
    (2, [(0, 1, float('nan'))]), (2, [(0, 1, float('inf'))]),
    (2, [(0, 1, '1/0')]), (2, [(0, 1, 'x')]), (2, [(0,)]),
    (2, 'bad'),
])
def test_invalid_graphs(n, edges):
    with pytest.raises(MetricTSPInputError):
        solve_metric_tsp(n, edges)


def test_size_checked_before_consuming_edges():
    def forbidden():
        raise AssertionError('edges were consumed')
        yield
    with pytest.raises(MetricTSPInputError):
        solve_metric_tsp(MAX_VERTICES + 1, forbidden())
