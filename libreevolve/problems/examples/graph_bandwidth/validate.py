"""Standalone sparse graph fixtures for the local Python validator."""

from collections.abc import Mapping, Sequence
from fractions import Fraction
from itertools import combinations
import json
from pathlib import Path
from random import Random

Graph = tuple[int, tuple[tuple[int, int], ...]]
Metrics = dict[str, float | int | bool]


def _graphs(size: int, seed: int) -> dict[str, Graph]:
    """Relabel each graph and canonicalize its edges to hide construction order."""
    rng = Random(seed)

    def shuffled(n: int, edges: list[tuple[int, int]]) -> Graph:
        labels = sorted(range(n), key=lambda _: rng.random())
        pairs = [(labels[u], labels[v]) for u, v in edges]
        return n, tuple(sorted((min(u, v), max(u, v)) for u, v in pairs))

    grid = []
    for v in range(size * size):
        if v % size:
            grid.append((v - 1, v))
        if v >= size:
            grid.append((v - size, v))
    n = 1 << size
    tree = [((v - 1) // 2, v) for v in range(1, n - 1)]
    cube = [(v, v ^ (1 << bit)) for v in range(n) for bit in range(size) if v & (1 << bit)]
    # Uniform random edge ranks give a fixed-size sparse sample without replacement.
    vertices = 6 * size
    pairs = sorted(combinations(range(vertices), 2), key=lambda _: rng.random())
    return {
        "grid": shuffled(size * size, grid),
        "tree": shuffled(n - 1, tree),
        "hypercube": shuffled(n, cube),
        "sparse_random": shuffled(vertices, pairs[: 2 * vertices]),
    }


# A scaffold runs without repository imports. The offline tests recompute both
# sets of reference pairs using graph_layout.cuthill_mckee and score_layout.
_TRAINING_REFERENCE = {
    "grid": (4, 46),
    "tree": (4, 33),
    "hypercube": (7, 75),
    "sparse_random": (10, 146),
}


def _score(graph: Graph, order: object) -> tuple[int, int] | None:
    n, edges = graph
    if type(order) is not list or len(order) != n:
        return None
    position = [-1] * n
    for i, v in enumerate(order):
        if type(v) is not int or not 0 <= v < n or position[v] != -1:
            return None
        position[v] = i

    # The later row gets the span to its earliest preceding neighbor. The
    # largest row span is also the largest absolute edge distance.
    spans = [0] * n
    for u, v in edges:
        left, right = sorted((position[u], position[v]))
        spans[right] = max(spans[right], right - left)
    return max(spans), sum(spans)


def _invalid() -> Metrics:
    return {"is_valid": False, "quality": 0.0, "bandwidth": 0, "profile": 0}


def _evaluate(
    code: str, graphs: dict[str, Graph], reference: Mapping[str, Sequence[int]]
) -> Metrics:
    namespace: dict[str, object] = {"__name__": "_candidate"}
    try:
        exec(compile(code, "<candidate>", "exec"), namespace)  # noqa: S102
    except (Exception, SystemExit):
        return _invalid()
    order_vertices = namespace.get("order_vertices")
    if not callable(order_vertices):
        return _invalid()

    quality = Fraction(0)
    bandwidth = profile = 0
    for family, graph in graphs.items():
        n, edges = graph
        try:
            order = order_vertices(n, list(edges))
        except (Exception, SystemExit):
            return _invalid()
        costs = _score(graph, order)
        if costs is None:
            return _invalid()
        bandwidth += costs[0]
        profile += costs[1]
        for base, cost in zip(reference[family], costs, strict=True):
            quality += Fraction(base, base + cost)
    return {
        "is_valid": True,
        "quality": float(quality / (2 * len(graphs))),
        "bandwidth": bandwidth,
        "profile": profile,
    }


def evaluate(code: str) -> Metrics:
    """Score a candidate on the four public training graphs only."""
    return _evaluate(code, _graphs(4, 769), _TRAINING_REFERENCE)


def evaluate_holdout(code: str) -> Metrics:
    """Report on a frozen candidate using the original bundle, not a scaffold."""
    path = Path(__file__).parent / "held_out" / "cases.json"
    spec = json.loads(path.read_text(encoding="utf-8"))
    return _evaluate(code, _graphs(spec["size"], spec["seed"]), spec["reference"])
