"""Exact crossing counts for two distinct graph drawing models.

Layered counts concern edges between adjacent ordered layers; straight-line
counts concern proper intersections in a particular geometric drawing. Neither
count establishes a graph's minimum crossing number. Both count crossing pairs
of edges, including separate pairs meeting at the same interior point.
"""

from collections.abc import Iterable, Sequence

# Keep a single implementation in the standalone validator so a scaffold can
# also run in an evaluator subprocess without the source tree on sys.path.
from libreevolve.problems.examples.graph_crossing_number.validate import (
    Coordinate as Coordinate,
    Point as Point,
    Vertex as Vertex,
    count_straight_line_crossings as count_straight_line_crossings,
)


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
