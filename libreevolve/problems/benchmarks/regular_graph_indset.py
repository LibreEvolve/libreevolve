"""Offline checks for small regular graphs and independent-set witnesses.

Vertices are numbered 0 through n-1; each adjacency row is a list or tuple.
At most 64 vertices are accepted. Up to EXACT_SIZE_CUTOFF vertices, an exact
branch-and-bound search determines the independence number. Above that cutoff,
callers must supply a witness and the reported fraction is only a lower bound.
Malformed graphs and witnesses raise ValueError with deterministic diagnostics.
"""

from collections import deque
from dataclasses import dataclass
from fractions import Fraction
from itertools import islice

EXACT_SIZE_CUTOFF = 24
MAX_VERTICES = 64


@dataclass(frozen=True)
class GraphVerification:
    """The graph's girth and an exact or witness-based independence fraction."""

    girth: int
    fraction: Fraction
    kind: str  # "exact" or "lower_bound"


def _girth(rows: list[tuple[int, ...]]) -> int:
    best = len(rows) + 1
    for root in range(len(rows)):
        distance = [-1] * len(rows)
        parent = [-1] * len(rows)
        distance[root] = 0
        queue = deque([root])
        while queue:
            vertex = queue.popleft()
            for neighbor in rows[vertex]:
                if distance[neighbor] == -1:
                    distance[neighbor] = distance[vertex] + 1
                    parent[neighbor] = vertex
                    queue.append(neighbor)
                elif parent[vertex] != neighbor:
                    best = min(best, distance[vertex] + distance[neighbor] + 1)
    return best


def _independence_number(masks: list[int]) -> int:
    best = 0

    def search(remaining: int, size: int) -> None:
        nonlocal best
        if size + remaining.bit_count() <= best:
            return
        if not remaining:
            best = size
            return
        # Branch on the highest remaining degree; ties choose the lowest index.
        vertices = (i for i in range(len(masks)) if remaining & (1 << i))
        vertex = max(vertices, key=lambda i: (masks[i] & remaining).bit_count())
        rest = remaining & ~(1 << vertex)
        search(rest & ~masks[vertex], size + 1)
        search(rest, size)

    search((1 << len(masks)) - 1, 0)
    return best


def verify_regular_graph(
    adjacency: list[list[int]] | tuple[tuple[int, ...], ...],
    degree: int,
    *,
    min_girth: int = 3,
    witness: list[int] | tuple[int, ...] | None = None,
) -> GraphVerification:
    """Validate a simple d-regular graph and return its independence fraction.

    ``degree`` must be 3 or 4 and ``min_girth`` an integer of at least 3.
    A supplied witness is checked even when exact search is used. Diagnostics
    follow vertex and row order, and independent-set fractions are exact.
    """
    if type(degree) is not int or degree not in (3, 4):
        raise ValueError("degree must be 3 or 4")
    if type(min_girth) is not int or min_girth < 3:
        raise ValueError("min_girth must be an integer of at least 3")
    if not isinstance(adjacency, (list, tuple)):
        raise ValueError("graph must contain 1 to 64 vertices")
    # Read one extra item to detect oversized inputs with a bounded snapshot.
    row_inventory = list(islice(adjacency, MAX_VERTICES + 1))
    n = len(row_inventory)
    if not 1 <= n <= MAX_VERTICES:
        raise ValueError("graph must contain 1 to 64 vertices")
    rows = []
    for vertex, row in enumerate(row_inventory):
        if not isinstance(row, (list, tuple)):
            raise ValueError(f"degree mismatch at vertex {vertex}")
        neighbors = tuple(islice(row, degree + 1))
        if len(neighbors) != degree:
            raise ValueError(f"degree mismatch at vertex {vertex}")
        seen = set()
        for neighbor in neighbors:
            if type(neighbor) is not int or not 0 <= neighbor < n:
                raise ValueError(f"neighbor out of range at vertex {vertex}")
            if neighbor == vertex:
                raise ValueError(f"loop at vertex {vertex}")
            if neighbor in seen:
                raise ValueError(f"repeated edge at vertex {vertex}")
            seen.add(neighbor)
        rows.append(tuple(sorted(neighbors)))
    for vertex, row in enumerate(rows):
        for neighbor in row:
            if vertex not in rows[neighbor]:
                raise ValueError(f"symmetry violation at edge {vertex}-{neighbor}")
    girth = _girth(rows)
    if girth < min_girth:
        raise ValueError(f"girth {girth} is below required {min_girth}")
    if witness is not None:
        if not isinstance(witness, (list, tuple)):
            raise ValueError("witness must be a list or tuple")
        seen_witness = set()
        for vertex in witness:
            if type(vertex) is not int or not 0 <= vertex < n or vertex in seen_witness:
                raise ValueError("witness contains an invalid or repeated vertex")
            seen_witness.add(vertex)
        for vertex in sorted(seen_witness):
            if any(neighbor in seen_witness for neighbor in rows[vertex]):
                raise ValueError(f"witness contains adjacent vertices at {vertex}")
    if n <= EXACT_SIZE_CUTOFF:
        masks = [sum(1 << neighbor for neighbor in row) for row in rows]
        return GraphVerification(girth, Fraction(_independence_number(masks), n), "exact")
    if witness is None:
        raise ValueError("witness required above exact size cutoff")
    return GraphVerification(girth, Fraction(len(seen_witness), n), "lower_bound")
