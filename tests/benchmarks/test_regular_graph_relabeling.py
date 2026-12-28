"""Independent oracles for regular-graph relabeling and row ordering."""

from collections import deque
from fractions import Fraction
from itertools import combinations

import pytest

from libreevolve.problems.benchmarks.regular_graph_indset import (
    EXACT_SIZE_CUTOFF,
    verify_regular_graph,
)


def complete(n):
    return [[v for v in range(n) if v != u] for u in range(n)]


def complete_bipartite(n):
    return [list(range(n, 2 * n)) if u < n else list(range(n))
            for u in range(2 * n)]


def disjoint_union(*graphs):
    rows = []
    for graph in graphs:
        offset = len(rows)
        rows.extend([[offset + v for v in row] for row in graph])
    return rows


def prism(n):
    return [[(u // n) * n + (u + 1) % n,
             (u // n) * n + (u - 1) % n, (u + n) % (2 * n)]
            for u in range(2 * n)]


def independence_fraction(graph):
    vertices = range(len(graph))
    alpha = max(len(subset) for size in range(len(graph) + 1)
                for subset in combinations(vertices, size)
                if all(v not in graph[u] for u, v in combinations(subset, 2)))
    return Fraction(alpha, len(graph))


def edge_deletion_girth(graph):
    distances = []
    for u, row in enumerate(graph):
        for v in row:
            if u >= v:
                continue
            queue = deque([(u, 0)])
            seen = {u}
            while queue:
                current, distance = queue.popleft()
                if current == v:
                    distances.append(distance + 1)
                    break
                for neighbor in graph[current]:
                    if {current, neighbor} == {u, v} or neighbor in seen:
                        continue
                    seen.add(neighbor)
                    queue.append((neighbor, distance + 1))
    return min(distances)


def relabel(graph, mapping):
    """Map old vertex labels to new labels and reverse every adjacency row."""
    result = [[] for _ in graph]
    for old, row in enumerate(graph):
        result[mapping[old]] = [mapping[v] for v in reversed(row)]
    return result


PETERSEN = [[1, 4, 5], [0, 2, 6], [1, 3, 7], [2, 4, 8], [0, 3, 9],
            [0, 7, 8], [1, 8, 9], [2, 5, 9], [3, 5, 6], [4, 6, 7]]


@pytest.mark.parametrize("graph,degree", [
    (complete(4), 3),
    (complete_bipartite(3), 3),
    (PETERSEN, 3),
    (disjoint_union(complete(4), complete_bipartite(3)), 3),
    (complete(5), 4),
    (complete_bipartite(4), 4),
    (disjoint_union(complete(5), complete(5)), 4),
], ids=["k4", "k33", "petersen", "disconnected-cubic", "k5", "k44",
        "disconnected-four-regular"])
def test_exact_results_survive_relabeling_and_row_reordering(graph, degree):
    expected_fraction = independence_fraction(graph)
    expected_girth = edge_deletion_girth(graph)
    original = verify_regular_graph(graph, degree)
    assert original.kind == "exact"
    assert original.fraction == expected_fraction
    assert original.girth == expected_girth
    n = len(graph)
    permutations = [list(range(n)), list(reversed(range(n))),
                    [(i + 3) % n for i in range(n)]]
    for mapping in permutations:
        transformed = relabel(graph, mapping)
        result = verify_regular_graph(transformed, degree)
        assert result.kind == "exact"
        assert result.fraction == expected_fraction
        assert result.girth == expected_girth
        assert result == original


def test_large_witness_must_follow_relabeling():
    graph = prism(EXACT_SIZE_CUTOFF // 2 + 1)
    witness = [0, 2]
    mapping = list(range(len(graph)))
    mapping[1], mapping[2] = mapping[2], mapping[1]
    transformed = relabel(graph, mapping)
    transported = [mapping[v] for v in witness]

    before = verify_regular_graph(graph, 3, witness=witness)
    after = verify_regular_graph(transformed, 3, witness=transported)
    assert before.kind == after.kind == "lower_bound"
    assert before.fraction == after.fraction == Fraction(len(witness), len(graph))
    assert before.girth == after.girth == edge_deletion_girth(graph)
    assert witness[1] in transformed[witness[0]]
    with pytest.raises(ValueError, match="witness contains adjacent"):
        verify_regular_graph(transformed, 3, witness=witness)
