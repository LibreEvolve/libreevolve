"""Exact graph layout scores and a deterministic Cuthill--McKee baseline.

Vertices are integer IDs in ``range(n)`` and edges are undirected pairs.
Repeated edges and self-loops do not change the graph's scores or degrees.
This module evaluates supplied graphs; it does not generate benchmark cases
or provide held-out evaluation.
"""

from collections import deque
from collections.abc import Iterable, Sequence


def _adjacency(n: int, edges: Iterable[tuple[int, int]]) -> list[set[int]]:
    if type(n) is not int:
        raise TypeError("n must be an integer")
    if n < 0:
        raise ValueError("n must be nonnegative")
    adjacency: list[set[int]] = [set() for _ in range(n)]
    for edge in edges:
        if not isinstance(edge, (tuple, list)) or len(edge) != 2:
            raise ValueError("each edge must be a pair of vertex IDs")
        u, v = edge
        if type(u) is not int or type(v) is not int:
            raise TypeError("edge endpoints must be integers")
        if not (0 <= u < n and 0 <= v < n):
            raise ValueError("edge endpoint out of range")
        if u != v:
            adjacency[u].add(v)
            adjacency[v].add(u)
    return adjacency


def score_layout(
    n: int, edges: Iterable[tuple[int, int]], order: Sequence[int]
) -> tuple[int, int]:
    """Return ``(bandwidth, profile)`` for a permutation of vertex IDs.

    The order must be a sequence of integer IDs, such as a list, tuple,
    ``range``, or ``collections.UserList``. Strings, bytes, and bytearrays
    are rejected.

    Profile sums the distance from each vertex to its earliest preceding
    neighbor; vertices without one contribute zero. Empty graphs score (0, 0).
    Invalid graphs and orders raise TypeError or ValueError.
    """
    adjacency = _adjacency(n, edges)
    if not isinstance(order, Sequence) or isinstance(order, (str, bytes, bytearray)):
        raise TypeError(
            "order must be a sequence of vertex IDs (excluding str, bytes, and bytearray)"
        )
    if len(order) != n:
        raise ValueError("order must contain every vertex exactly once")
    positions = [-1] * n
    for position, vertex in enumerate(order):
        if type(vertex) is not int:
            raise TypeError("vertex IDs must be integers")
        if not 0 <= vertex < n or positions[vertex] != -1:
            raise ValueError("order must be a permutation of vertex IDs")
        positions[vertex] = position

    bandwidth = 0
    profile = 0
    for vertex, neighbors in enumerate(adjacency):
        position = positions[vertex]
        earliest = position
        for neighbor in neighbors:
            other = positions[neighbor]
            bandwidth = max(bandwidth, abs(position - other))
            earliest = min(earliest, other)
        profile += position - earliest
    return bandwidth, profile


def cuthill_mckee(n: int, edges: Iterable[tuple[int, int]]) -> list[int]:
    """Return a deterministic Cuthill--McKee ordering of all vertices.

    Start each component at the unvisited vertex with lowest (degree, ID).
    Traverse breadth first, enqueuing each vertex's unvisited neighbors by
    (degree, ID). Degrees count distinct non-self neighbors in the full graph.
    """
    adjacency = _adjacency(n, edges)
    degree = [len(neighbors) for neighbors in adjacency]
    key = lambda vertex: (degree[vertex], vertex)
    remaining = set(range(n))
    order: list[int] = []
    for root in sorted(remaining, key=key):
        if root not in remaining:
            continue
        remaining.remove(root)
        queue = deque([root])
        while queue:
            vertex = queue.popleft()
            order.append(vertex)
            neighbors = sorted(adjacency[vertex] & remaining, key=key)
            remaining.difference_update(neighbors)
            queue.extend(neighbors)
    return order
