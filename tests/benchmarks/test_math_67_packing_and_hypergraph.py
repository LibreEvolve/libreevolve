from fractions import Fraction as F
from itertools import combinations
from pathlib import Path

import pytest
import numpy as np

from libreevolve.problems.benchmarks.math_67_packing_and_hypergraph import (
    MAX_ENUMERATION_WORK,
    MAX_DISCS,
    MAX_POLYGON_VERTICES,
    MAX_SPHERES,
    verify_disc_packing,
    verify_hypergraph,
    verify_sphere_packing,
)


def test_tangent_spheres_and_exact_sum():
    result = verify_sphere_packing([((F(1, 4), F(1, 4), F(1, 4)), F(1, 4)),
                                    ((F(3, 4), F(1, 4), F(1, 4)), F(1, 4))])
    assert result.valid and result.radius_sum == F(1, 2)


def test_fixed_width_fraction_components_use_exact_arithmetic():
    center = (F(np.int64(1), np.int64(2)),) * 3
    radius = F(np.int64(1600000000), np.int64(4000000001))
    result = verify_sphere_packing([(center, radius), (center, radius)])
    assert not result.valid and result.radius_sum is None

    result = verify_sphere_packing([(center, radius)])
    assert result.valid and result.radius_sum == F(1600000000, 4000000001)
    assert type(result.radius_sum.numerator) is int
    assert type(result.radius_sum.denominator) is int


def test_tiny_overlap_and_boundary_escape():
    eps = F(1, 10**30)
    overlap = verify_sphere_packing([((F(1, 4), F(1, 4), F(1, 4)), F(1, 4)),
                                     ((F(3, 4) - eps, F(1, 4), F(1, 4)), F(1, 4))])
    assert not overlap.valid and overlap.radius_sum is None
    for axis in range(3):
        for position in (F(1, 4) - eps, F(3, 4) + eps):
            center = [F(1, 2)] * 3
            center[axis] = position
            result = verify_sphere_packing([(center, F(1, 4))])
            assert not result.valid and result.radius_sum is None


def test_disc_packing_triangle_both_windings_and_tiny_escape():
    triangle = [(0, 0), (4, 0), (0, 3)]
    discs = [((1, 1), 1)]
    result = verify_disc_packing(triangle, discs)
    assert result.valid and result.radius_sum == F(1)
    assert verify_disc_packing(list(reversed(triangle)), discs).radius_sum == F(1)

    eps = F(1, 10**30)
    moved = [((1 + eps, 1), 1)]
    result = verify_disc_packing(triangle, moved)
    assert not result.valid and result.radius_sum is None


def test_disc_packing_square_exact_sum_and_tiny_overlap():
    square = [(0, 0), (1, 0), (1, 1), (0, 1)]
    discs = [((F(1, 4), F(1, 2)), F(1, 4)),
             ((F(5, 8), F(1, 2)), F(1, 8))]
    result = verify_disc_packing(square, discs)
    assert result.valid and result.radius_sum == F(3, 8)

    overlap = [discs[0], ((F(5, 8) - F(1, 10**30), F(1, 2)), F(1, 8))]
    result = verify_disc_packing(square, overlap)
    assert not result.valid and result.radius_sum is None


@pytest.mark.parametrize("vertices", [
    [(0, 0), (1, 0), (1, 0), (0, 1)],
    [(0, 0), (1, 0), (2, 0), (0, 1)],
    [(0, 0), (2, 0), (1, 1), (2, 2), (0, 2)],
    [(0, 0), (2, 2), (0, 2), (2, 0)],
    [(0, 3), (2, -3), (-3, 1), (3, 1), (-2, -3)],
    [(0, 0), (1, 0), (0, 1), (0, 0)],
])
def test_disc_packing_rejects_malformed_polygons(vertices):
    with pytest.raises(ValueError):
        verify_disc_packing(vertices, [])


def test_disc_packing_rejects_malformed_discs_and_bounds():
    square = [(0, 0), (1, 0), (1, 1), (0, 1)]
    for discs in ([((0, 0), 0)], [((0.5, 0), F(1, 4))],
                  [((True, 0), F(1, 4))], [((0, 0, 0), F(1, 4))]):
        with pytest.raises(ValueError):
            verify_disc_packing(square, discs)
    with pytest.raises(ValueError):
        verify_disc_packing([(i, i * i) for i in range(MAX_POLYGON_VERTICES + 1)], [])
    with pytest.raises(ValueError):
        verify_disc_packing(square, [((F(1, 2), F(1, 2)), F(1, 8))] * (MAX_DISCS + 1))


@pytest.mark.parametrize("spheres", [
    [((0, 0, 0), 0)], [((0, 0, 0), -1)], [((0, 0), 1)],
    [((0.5, 0, 0), 1)], [((True, 0, 0), 1)],
    [((0, 0, 0), 1)] * (MAX_SPHERES + 1),
])
def test_malformed_spheres(spheres):
    with pytest.raises(ValueError):
        verify_sphere_packing(spheres)


def test_hypergraph_tetrahedron_and_missing_edge():
    edges = list(combinations(range(4), 3))
    result = verify_hypergraph(4, 3, 4, [tuple(reversed(e)) for e in edges[:-1]])
    assert result.valid and result.edge_count == 3 and result.forbidden_witness is None
    result = verify_hypergraph(4, 3, 4, edges)
    assert not result.valid and result.edge_count == 4
    assert result.forbidden_witness == (0, 1, 2, 3)


def test_hypergraph_vacuity_and_deterministic_witness():
    assert verify_hypergraph(2, 2, 3, [(0, 1)], max_work=0).valid
    result = verify_hypergraph(5, 2, 3, list(combinations(range(5), 2)))
    assert result.forbidden_witness == (0, 1, 2)


@pytest.mark.parametrize("n,r,t,edges", [
    (4, 3, 4, [(0, 1)]), (4, 3, 4, [(0, 1, 1)]),
    (4, 3, 4, [(0, 1, 4)]), (4, 3, 4, [(0, 1, True)]),
    (4, 3, 4, [(0, 1, 2), (2, 1, 0)]), (4, 0, 4, []),
    (4, 3, 2, []), (True, 1, 2, []),
])
def test_malformed_hypergraphs(n, r, t, edges):
    with pytest.raises(ValueError):
        verify_hypergraph(n, r, t, edges)


def test_enumeration_work_limit_is_checked_up_front():
    edges = list(combinations(range(4), 3))
    assert not verify_hypergraph(4, 3, 4, edges, max_work=4).valid
    with pytest.raises(ValueError, match="work"):
        verify_hypergraph(4, 3, 4, edges, max_work=3)
    for cap in (-1, True, MAX_ENUMERATION_WORK + 1):
        with pytest.raises(ValueError):
            verify_hypergraph(4, 3, 4, edges, max_work=cap)


def test_roadmap_lists_standalone_verifiers():
    roadmap = (Path(__file__).resolve().parents[2] / "docs" / "roadmap.md").read_text()
    section = roadmap.split("### 7. Math & Systems Benchmarks", 1)[1].split("### 8.", 1)[0]
    available = section.split("- Planned:", 1)[0]
    assert "verify_sphere_packing" in available
    assert "verify_disc_packing" in available
    assert "verify_hypergraph" in available
    assert "standalone" in available
    assert "regular\n  graph verifier" in available
    assert "independence fractions" in available
    assert "Hoffman certificates" in available
    assert "verify_hexagon_packing" in available
    assert "radial Fourier verifier" in available
