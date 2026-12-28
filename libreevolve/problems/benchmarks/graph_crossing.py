"""Exact crossing counts for two distinct graph drawing models.

Layered counts concern edges between adjacent ordered layers; straight-line
counts concern proper intersections in a particular geometric drawing. Neither
count establishes a graph's minimum crossing number. Both count crossing pairs
of edges, including separate pairs meeting at the same interior point.
"""

from collections.abc import Hashable, Iterable, Mapping, Sequence
from fractions import Fraction
from itertools import combinations
from typing import TypeVar

Vertex = TypeVar("Vertex", bound=Hashable)
Coordinate = int | Fraction
Point = tuple[Coordinate, Coordinate]


def count_layered_crossings(
    layers: Sequence[Sequence[Vertex]], edges: Iterable[tuple[Vertex, Vertex]]
) -> int:
    """Count inversions in each adjacent layer gap, excluding shared endpoints.

    Each vertex occurs in exactly one layer and each undirected edge must occur
    once, between adjacent layers. Edge endpoint order is immaterial.
    """
    positions: dict[Vertex, tuple[int, int]] = {}
    for layer_index, layer in enumerate(layers):
        for position, vertex in enumerate(layer):
            if vertex in positions:
                raise ValueError("vertex occurs more than once in layers")
            positions[vertex] = (layer_index, position)

    gaps: list[list[tuple[int, int]]] = [[] for _ in range(max(0, len(layers) - 1))]
    seen: set[frozenset[Vertex]] = set()
    for a, b in edges:
        if a not in positions or b not in positions:
            raise ValueError("edge references a missing vertex")
        la, pa = positions[a]
        lb, pb = positions[b]
        if abs(la - lb) != 1:
            raise ValueError("edges must connect adjacent layers")
        key = frozenset((a, b))
        if key in seen:
            raise ValueError("duplicate edge")
        seen.add(key)
        if la > lb:
            la, pa, pb = lb, pb, pa
        gaps[la].append((pa, pb))

    total = 0
    for gap_index, gap in enumerate(gaps):
        # Sorting equal left endpoints by right endpoint prevents counting them.
        gap.sort()
        tree = [0] * (len(layers[gap_index + 1]) + 1)
        inserted = 0
        for _, right in gap:
            index = right + 1
            prefix = 0
            while index:
                prefix += tree[index]
                index -= index & -index
            total += inserted - prefix
            index = right + 1
            while index < len(tree):
                tree[index] += 1
                index += index & -index
            inserted += 1
    return total


def _orientation(a: Point, b: Point, c: Point) -> Coordinate:
    return (b[0] - a[0]) * (c[1] - a[1]) - (b[1] - a[1]) * (c[0] - a[0])


def _inside(a: Point, b: Point, p: Point) -> bool:
    return (
        _orientation(a, b, p) == 0
        and min(a[0], b[0]) <= p[0] <= max(a[0], b[0])
        and min(a[1], b[1]) <= p[1] <= max(a[1], b[1])
        and p != a
        and p != b
    )


def count_straight_line_crossings(
    vertices: Mapping[Vertex, Point], edges: Iterable[tuple[Vertex, Vertex]]
) -> int:
    """Count proper crossings of straight segments using exact coordinates.

    Coordinates must be integers or Fractions. Coincident vertices, duplicate
    edges, loops, and any vertex in an unrelated edge's interior are invalid;
    this also rejects overlapping segments. Isolated vertices are validated.
    Shared endpoints are not crossings. Multiple edge pairs at one point are
    counted separately.
    """
    points: dict[Vertex, Point] = {}
    for vertex, point in vertices.items():
        if len(point) != 2 or any(type(value) not in (int, Fraction) for value in point):
            raise ValueError("coordinates must be integer or Fraction pairs")
        points[vertex] = (point[0], point[1])
    if len(set(points.values())) != len(points):
        raise ValueError("vertices must have distinct coordinates")

    segments: list[tuple[Vertex, Vertex]] = []
    seen: set[frozenset[Vertex]] = set()
    for a, b in edges:
        if a not in points or b not in points:
            raise ValueError("edge references a missing vertex")
        key = frozenset((a, b))
        if len(key) != 2 or key in seen:
            raise ValueError("loops and duplicate edges are invalid")
        seen.add(key)
        segments.append((a, b))
    for a, b in segments:
        if any(v != a and v != b and _inside(points[a], points[b], p) for v, p in points.items()):
            raise ValueError("vertex lies in an unrelated edge interior")

    crossings = 0
    for (a, b), (c, d) in combinations(segments, 2):
        if len({a, b, c, d}) != 4:
            continue
        ab_c = _orientation(points[a], points[b], points[c])
        ab_d = _orientation(points[a], points[b], points[d])
        cd_a = _orientation(points[c], points[d], points[a])
        cd_b = _orientation(points[c], points[d], points[b])
        if ab_c * ab_d < 0 and cd_a * cd_b < 0:
            crossings += 1
    return crossings
