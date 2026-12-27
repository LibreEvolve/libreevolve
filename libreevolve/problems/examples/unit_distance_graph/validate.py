"""Finite approximate unit-distance certificates, independent of the benchmark runner.

Coordinates are finite decimal numbers (integers, floats, Decimal or decimal
strings); floats use their shortest decimal representation. Squared distances
are compared exactly as rational numbers, with inclusive tolerances: distinct
vertices are at least 10^-6 apart and supplied edges differ from squared unit
length by at most 10^-12. This certifies the stated numerical model, not exact
algebraic geometry or a general plane-coloring result. Non-edges need not be
more than unit distance apart. The graph and search have explicit size limits.
"""

from decimal import Decimal, InvalidOperation
from fractions import Fraction

MAX_VERTICES = 64
MAX_SEARCH_NODES = 1_000_000
DEFAULT_SEARCH_NODES = 100_000
_SEPARATION_SQUARED = Fraction(1, 10**12)
_EDGE_TOLERANCE = Fraction(1, 10**12)


def _number(value):
    if type(value) not in (int, float, str, Decimal):
        raise ValueError
    try:
        # Limit the representation before constructing arbitrary-size rationals.
        text = str(value)
        if len(text) > 128:
            raise ValueError
        number = Decimal(text)
        if not number.is_finite() or len(number.as_tuple().digits) > 100:
            raise ValueError
        if not -100 <= number.as_tuple().exponent <= 100:
            raise ValueError
        return Fraction(number)
    except (InvalidOperation, ValueError, OverflowError):
        raise ValueError from None


def _colorable(adjacency, colors, max_nodes):
    """DSATUR with color symmetry breaking; None means budget exhausted."""
    assigned = [-1] * len(adjacency)
    nodes = 0

    def search(colored, used):
        nonlocal nodes
        if nodes >= max_nodes:
            return None
        nodes += 1
        if colored == len(assigned):
            return True
        vertex = max(
            (v for v in range(len(assigned)) if assigned[v] < 0),
            key=lambda v: (
                len({assigned[w] for w in adjacency[v] if assigned[w] >= 0}),
                len(adjacency[v]),
                -v,
            ),
        )
        forbidden = {assigned[w] for w in adjacency[vertex] if assigned[w] >= 0}
        for color in range(min(colors, used + 1)):
            if color in forbidden:
                continue
            assigned[vertex] = color
            result = search(colored + 1, max(used, color + 1))
            assigned[vertex] = -1
            if result is not False:
                return result
        return False

    return search(0, 0)


def verify_graph(points, edges, requested_colors, *, max_nodes=DEFAULT_SEARCH_NODES):
    """Check geometry then decide whether fewer than requested_colors suffice.

    Status is 'proved', 'colorable', 'exhausted', or 'invalid'. Only 'proved'
    supplies a lower bound and a score (bound / vertex count); all other scores
    are zero. An exhausted search makes no claim about colorability.
    """
    def invalid(reason):
        return {'status': 'invalid', 'reason': reason, 'chromatic_lower_bound': None, 'score': 0.0}

    if type(points) not in (list, tuple) or not 1 <= len(points) <= MAX_VERTICES:
        return invalid('invalid_vertex_count')
    if type(requested_colors) is not int or not 1 <= requested_colors <= len(points) + 1:
        return invalid('invalid_requested_colors')
    if type(max_nodes) is not int or not 0 <= max_nodes <= MAX_SEARCH_NODES:
        return invalid('invalid_search_budget')
    if type(edges) not in (list, tuple) or len(edges) > len(points) * (len(points) - 1) // 2:
        return invalid('invalid_edges')
    try:
        coordinates = []
        for point in points:
            if type(point) not in (list, tuple) or len(point) != 2:
                return invalid('invalid_coordinate')
            coordinates.append((_number(point[0]), _number(point[1])))
    except ValueError:
        return invalid('invalid_coordinate')

    adjacency = [set() for _ in points]
    for edge in edges:
        if type(edge) not in (list, tuple) or len(edge) != 2:
            return invalid('invalid_edge')
        u, v = edge
        if (type(u) is not int or type(v) is not int or
                not 0 <= u < len(points) or not 0 <= v < len(points) or u == v):
            return invalid('invalid_edge')
        if v in adjacency[u]:
            return invalid('duplicate_edge')
        adjacency[u].add(v)
        adjacency[v].add(u)

    for u in range(len(points)):
        for v in range(u):
            distance = sum((coordinates[u][i] - coordinates[v][i]) ** 2 for i in (0, 1))
            if distance < _SEPARATION_SQUARED:
                return invalid('vertices_too_close')
            if v in adjacency[u] and abs(distance - 1) > _EDGE_TOLERANCE:
                return invalid('non_unit_edge')

    result = _colorable(adjacency, requested_colors - 1, max_nodes)
    status = 'exhausted' if result is None else 'colorable' if result else 'proved'
    return {
        'status': status,
        'reason': None,
        'chromatic_lower_bound': requested_colors if status == 'proved' else None,
        'score': requested_colors / len(points) if status == 'proved' else 0.0,
    }
