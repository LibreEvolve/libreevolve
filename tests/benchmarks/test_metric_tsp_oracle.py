"""Independent checks of the bounded exact metric tour oracle."""

from fractions import Fraction
from itertools import permutations, product

import pytest
import numpy as np

from libreevolve.problems.benchmarks.tcs_hardness import metric_tsp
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


@pytest.mark.parametrize('level', ['edges', 'row'])
def test_numpy_limits_do_not_convert_whole_arrays(level):
    class NoToList(np.ndarray):
        def tolist(self):
            raise AssertionError('whole array was converted')

    oversized_edges = np.broadcast_to([0, 1], (100_000_000, 2)).view(NoToList)
    oversized_row = np.broadcast_to(0, (100_000_000,)).view(NoToList)
    if level == 'edges':
        with pytest.raises(MetricTSPInputError, match='edges exceeds the limit'):
            solve_metric_tsp(2, oversized_edges)
    else:
        with pytest.raises(MetricTSPInputError, match=r'edges\[0\] exceeds the limit'):
            solve_metric_tsp(2, [oversized_row])


def test_numpy_values_and_scalar_arrays():
    result = solve_metric_tsp(2, np.array([[0, 1, 0.1]], dtype=object))
    assert result.edges == ((0, 1, Fraction(0.1)),)
    result = solve_metric_tsp(2, [np.array([0, 1, np.float32(0.1)], dtype=object)])
    assert result.edges[0][2] == Fraction(float(np.float32(0.1)))
    for edges in (np.array(1), [np.array(1)]):
        with pytest.raises(MetricTSPInputError, match='must be a sequence'):
            solve_metric_tsp(2, edges)


def test_fraction_with_numpy_integer_components():
    weight = Fraction(np.int64(1), np.int64(2))
    result = solve_metric_tsp(2, [(0, 1, weight)])
    assert result.cost == 1
    assert type(result.edges[0][2].numerator) is int
    assert type(result.edges[0][2].denominator) is int


@pytest.mark.parametrize('value', [np.datetime64(1, 'ns'), np.timedelta64(1, 'ns')])
@pytest.mark.parametrize('position', [0, 1, 2])
def test_numpy_temporal_scalars_rejected(value, position):
    edge = [0, 1, 1]
    edge[position] = value
    with pytest.raises(MetricTSPInputError):
        solve_metric_tsp(2, [edge])


@pytest.mark.parametrize('dtype', ['M8[ns],i8,i8', 'i8,i8,m8[ns]'])
def test_numpy_temporal_record_fields_rejected(dtype):
    edges = np.array([(0, 1, 2)], dtype=dtype)
    with pytest.raises(MetricTSPInputError):
        solve_metric_tsp(2, edges)


def test_oversized_numpy_record_is_never_unpacked():
    class NoUnpack(np.record):
        def item(self):
            pytest.fail("unpacked the entire record")

    row = np.zeros(1, dtype=(NoUnpack, 'i8,i8,i8,i8'))[0]
    with pytest.raises(MetricTSPInputError):
        solve_metric_tsp(2, [row])


@pytest.mark.parametrize('value', [np.datetime64(2, 'ns'), np.timedelta64(2, 'ns')])
def test_numpy_temporal_vertex_count_rejected(value):
    with pytest.raises(MetricTSPInputError):
        solve_metric_tsp(value, [(0, 1)])


@pytest.mark.parametrize('weight', [
    '1e301', '1e-301', '1E+10000000000', '1e-10000000000',
    ' ' * 257 + '1', '1' * 257,
    1 << 2048, Fraction(1, 1 << 2048),
    str(1 << 2048),  # long strings are rejected before parsing
])
def test_weight_bounds_reject_oversized_inputs(weight):
    with pytest.raises(MetricTSPInputError):
        solve_metric_tsp(2, [(0, 1, weight)])


@pytest.mark.parametrize('weight', [Fraction(1 << 2048, 3), Fraction(3, 1 << 2048)])
def test_oversized_fraction_rejected_before_reconstruction(weight, monkeypatch):
    def forbidden(*args):
        pytest.fail("rebuilt an oversized fraction")

    monkeypatch.setattr(metric_tsp, "Fraction", forbidden)
    with pytest.raises(MetricTSPInputError, match="too large"):
        solve_metric_tsp(2, [(0, 1, weight)])


def test_weight_bounds_accept_boundary_and_exact_values():
    for weight in ('1e300', '1e-300', 1 << 2047,
                   Fraction(1, 1 << 2047), 5e-324, '1_0e+2'):
        result = solve_metric_tsp(2, [(0, 1, weight)])
        assert result.edges[0][2] == Fraction(weight)
        assert result.cost == 2 * Fraction(weight)


def test_generator_reusing_edge_buffer():
    def edges():
        row = [0, 1, 1]
        yield row
        row[2] = 5
        yield row

    result = solve_metric_tsp(2, edges())
    assert result.edges == ((0, 1, Fraction(1)), (0, 1, Fraction(5)))
    assert result.cost == 2


def test_edge_limit_reads_only_one_extra_row():
    def edges():
        for _ in range(MAX_EDGES):
            yield (0, 1)
        yield None
        pytest.fail("read beyond the overflow row")

    with pytest.raises(MetricTSPInputError, match="edges exceeds the limit"):
        solve_metric_tsp(2, edges())
