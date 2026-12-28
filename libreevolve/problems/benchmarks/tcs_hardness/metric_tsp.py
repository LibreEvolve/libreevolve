"""Exact metric-closure TSP oracle for small undirected multigraphs.

Vertices are integers 0..n-1. Edges are [u, v] or [u, v, weight],
with a default weight of one. NumPy record rows are unsupported.
Weight inputs use the neighboring MAX-k-CUT
verifier's exact rational conventions (including exact binary floats), subject
to the bounds below. Weight strings are at most 256 characters including
whitespace, and scientific exponents have magnitude at most 300. Each parsed
weight's reduced numerator and denominator have at most 2048 bits.
The position of each edge in the returned tuple is its identity; parallel
edges are retained even when they do not affect shortest paths.

The returned tour starts and ends at zero and visits each vertex once.
Among minimum-cost tours it is the lexicographically smallest such tuple.
This is an unconstrained metric tour oracle, not a gadget reduction verifier.
"""

from dataclasses import dataclass
from fractions import Fraction
from itertools import islice
import numbers
from typing import Iterable, Iterator, Mapping

import numpy as np

from .gadget_verifier import GadgetInputError, _as_int, _parse_rational

MAX_VERTICES = 10
MAX_EDGES = 512
MAX_WEIGHT_STRING_LENGTH = 256
MAX_WEIGHT_EXPONENT = 300
MAX_WEIGHT_BITS = 2048


class MetricTSPInputError(ValueError):
    """The graph is malformed, disconnected, or exceeds the oracle's bounds."""


@dataclass(frozen=True)
class MetricTour:
    """Immutable input edges, shortest-path distances, and optimal tour."""

    edges: tuple[tuple[int, int, Fraction], ...]
    distances: tuple[tuple[Fraction, ...], ...]
    tour: tuple[int, ...]
    cost: Fraction


def _bounded_items(value: object, limit: int, where: str) -> Iterator[object]:
    if (isinstance(value, (str, bytes, Mapping))
            or isinstance(value, np.ndarray) and value.ndim == 0
            or not isinstance(value, Iterable)):
        raise MetricTSPInputError(f"{where} must be a sequence")
    for index, item in enumerate(islice(value, limit + 1)):
        if index == limit:
            raise MetricTSPInputError(f"{where} exceeds the limit of {limit}")
        # item() unpacks every record field and can turn dates into integers.
        if isinstance(item, np.void):
            raise MetricTSPInputError(f"{where}[{index}] must not be a NumPy record")
        if isinstance(item, (np.datetime64, np.timedelta64)):
            raise MetricTSPInputError(f"{where}[{index}] must not be a date or duration")
        yield item.item() if isinstance(item, np.generic) else item


def _bounded_weight(value: object, where: str) -> Fraction:
    if isinstance(value, str):
        if len(value) > MAX_WEIGHT_STRING_LENGTH:
            raise MetricTSPInputError(f"{where}: weight string is too long")
        # Check the exponent before Fraction can expand it into a power of ten.
        exponent = value.strip().lower().rpartition('e')
        if exponent[1]:
            try:
                magnitude = abs(int(exponent[2]))
            except ValueError:
                pass  # The rational parser reports malformed input.
            else:
                if magnitude > MAX_WEIGHT_EXPONENT:
                    raise MetricTSPInputError(f"{where}: weight exponent is too large")
    if isinstance(value, numbers.Integral) and int(value).bit_length() > MAX_WEIGHT_BITS:
        raise MetricTSPInputError(f"{where}: weight numerator is too large")
    weight = _parse_rational(value, where)
    numerator = int(weight.numerator)
    denominator = int(weight.denominator)
    if numerator.bit_length() > MAX_WEIGHT_BITS or denominator.bit_length() > MAX_WEIGHT_BITS:
        raise MetricTSPInputError(f"{where}: weight numerator or denominator is too large")
    return Fraction(numerator, denominator)


def solve_metric_tsp(n: object, edges: object) -> MetricTour:
    """Validate a bounded multigraph and solve its metric-closure tour exactly.

    Raises MetricTSPInputError for invalid input. At most MAX_VERTICES vertices
    and MAX_EDGES edges are supported. Loops and disconnected graphs are
    rejected. The dynamic program takes O(n^2 2^n) states/transitions.
    """
    try:
        if isinstance(n, (np.datetime64, np.timedelta64)):
            raise MetricTSPInputError("n must be an integer")
        count = _as_int(n, "n")
        if not 2 <= count <= MAX_VERTICES:
            raise MetricTSPInputError(f"n must be between 2 and {MAX_VERTICES}")
        parsed = []
        # A producer may reuse its row buffer on the next iteration.
        for i, row in enumerate(_bounded_items(edges, MAX_EDGES, "edges")):
            items = list(_bounded_items(row, 3, f"edges[{i}]"))
            if len(items) not in (2, 3):
                raise MetricTSPInputError(f"edges[{i}] must have two or three items")
            u = _as_int(items[0], f"edges[{i}][0]")
            v = _as_int(items[1], f"edges[{i}][1]")
            if not (0 <= u < count and 0 <= v < count) or u == v:
                raise MetricTSPInputError(f"edges[{i}] has invalid endpoints")
            weight = _bounded_weight(items[2], f"edges[{i}][2]") if len(items) == 3 else Fraction(1)
            if weight <= 0:
                raise MetricTSPInputError(f"edges[{i}] weight must be positive")
            parsed.append((u, v, weight))
        if not parsed:
            raise MetricTSPInputError("at least one edge is required")
    except GadgetInputError as exc:
        raise MetricTSPInputError(str(exc)) from exc

    dist: list[list[Fraction | None]] = [[None] * count for _ in range(count)]
    for i in range(count):
        dist[i][i] = Fraction(0)
    for u, v, weight in parsed:
        old = dist[u][v]
        if old is None or weight < old:
            dist[u][v] = dist[v][u] = weight
    for k in range(count):
        for i in range(count):
            for j in range(count):
                left, right = dist[i][k], dist[k][j]
                if left is not None and right is not None:
                    candidate = left + right
                    if dist[i][j] is None or candidate < dist[i][j]:
                        dist[i][j] = candidate
    if any(value is None for row in dist for value in row):
        raise MetricTSPInputError("graph is disconnected")
    metric = tuple(tuple(value for value in row if value is not None) for row in dist)

    # Each state retains the cheapest prefix, breaking ties lexicographically.
    states: dict[tuple[int, int], tuple[Fraction, tuple[int, ...]]] = {
        (1, 0): (Fraction(0), (0,))
    }
    for mask in range(1, 1 << count, 2):
        for last in range(count):
            state = states.get((mask, last))
            if state is None:
                continue
            cost, path = state
            for nxt in range(1, count):
                if mask & (1 << nxt):
                    continue
                key = (mask | (1 << nxt), nxt)
                candidate = (cost + metric[last][nxt], (*path, nxt))
                if key not in states or candidate < states[key]:
                    states[key] = candidate
    full = (1 << count) - 1
    cost, tour = min((value + metric[last][0], (*path, 0))
                     for (mask, last), (value, path) in states.items() if mask == full)
    return MetricTour(tuple(parsed), metric, tour, cost)
