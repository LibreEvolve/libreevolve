"""Exact straight-line geometry and public drawing task, self-contained for scaffolds."""

from collections.abc import Callable, Hashable, Iterable, Mapping
from fractions import Fraction
from itertools import combinations, product
from typing import TypeVar

Vertex = TypeVar("Vertex", bound=Hashable)
Coordinate = int | Fraction
Point = tuple[Coordinate, Coordinate]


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


# The candidate chooses coordinates, never the graph or its edge set.
VERTEX_COUNTS = {"K5,5": 10, "K6,6": 12, "Q3": 8, "Q4": 16}
TARGETS = {"K5,5": 16, "K6,6": 36}
MAX_COORDINATE = 1_000_000


def graph_edges(name: str) -> list[tuple[int, int]]:
    n = VERTEX_COUNTS[name]
    if name in TARGETS:
        return list(product(range(n // 2), range(n // 2, n)))
    return [(u, v) for u, v in combinations(range(n), 2) if (u ^ v).bit_count() == 1]


def _invalid(reason: str, case: str | None = None) -> dict:
    return {
        "is_valid": False,
        "crossing_score": 0.0,
        "bipartite_targets_met": 0,
        "outputs": {"reason": reason, "case": case},
    }


def score_solver(solve: Callable[[str], object]) -> dict:
    """Check each drawing before the next call can change its coordinates."""
    counts: dict[str, int] = {}
    for name, size in VERTEX_COUNTS.items():
        try:
            drawing = solve(name)
        except Exception:
            return _invalid("candidate_raised", name)
        if type(drawing) not in (list, tuple) or len(drawing) != size:
            return _invalid("wrong_vertex_count", name)
        vertices: dict[int, Point] = {}
        for vertex, pair in enumerate(drawing):
            if type(pair) not in (list, tuple) or len(pair) != 2:
                return _invalid("malformed_point", name)
            if any(type(x) is not int or abs(x) > MAX_COORDINATE for x in pair):
                return _invalid("invalid_coordinate", name)
            vertices[vertex] = (pair[0], pair[1])
        try:
            counts[name] = count_straight_line_crossings(vertices, graph_edges(name))
        except ValueError as error:
            return _invalid(str(error), name)

    total = sum(counts.values())
    return {
        "is_valid": True,
        "crossing_score": 1 / (1 + total),
        "bipartite_targets_met": sum(counts[name] <= target for name, target in TARGETS.items()),
        "outputs": {"reason": None, "crossings": counts, "total_crossings": total},
    }


def evaluate(code: str) -> dict:
    """Cascade entry point for the four public drawings."""
    namespace: dict = {"__name__": "_libreevolve_candidate"}
    try:
        exec(compile(code, "<candidate>", "exec"), namespace)  # noqa: S102
    except Exception:
        return _invalid("candidate_load_failed")
    solve = namespace.get("solve")
    if not callable(solve):
        return _invalid("missing_solve")
    return score_solver(solve)


def reference_cases(root: str) -> list[str]:
    return list(VERTEX_COUNTS)


def reference_score(root: str, cases: list[str], outputs: list[object]) -> dict:
    """Recompute counts from JSON witnesses in the standalone reference bundle."""
    if cases != reference_cases(root) or type(outputs) is not list or len(outputs) != len(cases):
        verdict = _invalid("unexpected_cases_or_outputs")
    else:
        drawings = dict(zip(cases, outputs, strict=True))
        verdict = score_solver(drawings.__getitem__)
    return {
        "is_valid": verdict["is_valid"],
        "score": verdict["crossing_score"],
        "bipartite_targets_met": verdict["bipartite_targets_met"],
        **verdict["outputs"],
    }
