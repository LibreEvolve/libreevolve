"""Bounded, offline routing experiments on explicit undirected networks.

Allocations are offered rates, not capacity-feasible flows. Each connected
commodity must allocate its entire demand over simple, live paths. Totals
must match exactly using the supplied integer or binary float values. An
unreachable commodity must allocate nothing. For each path, delivery is its
offered rate multiplied by the smallest capacity/load ratio on that path,
capped at one. This deterministic proportional bottleneck model is an
approximation, not a packet simulator or an optimal flow solver.

The equal-cost baseline splits equally across all minimum-hop paths; it
recomputes routes after failures. All limits apply to caller-supplied inputs,
including the number of enumerated paths and allocations.
"""
from __future__ import annotations

from fractions import Fraction
import math

# Keep the standalone API while sharing the scorer with the portable validator.
from libreevolve.problems.examples.resilient_routing_opt.routing_simulator import (
    MAX_DEMANDS, MAX_LINKS, MAX_PATHS, Allocation, Demand, Evaluation, Link,
    Network, StateResult, _distances, _graph, evaluate, evaluate_state, failure_scenarios,
)

__all__ = [
    "MAX_DEMANDS", "MAX_LINKS", "MAX_PATHS", "Allocation", "Demand", "Evaluation",
    "Link", "Network", "StateResult", "equal_cost", "evaluate", "evaluate_state",
    "failure_scenarios",
]


def equal_cost(network: Network, failed: frozenset[str]) -> tuple[Allocation, ...]:
    """Split demand equally among all shortest live paths (at most MAX_PATHS)."""
    graph = _graph(network, failed)
    result: list[Allocation] = []
    path_count = 0
    for demand in network.demands:
        distance = _distances(graph, demand.target)
        if demand.source not in distance:
            continue
        paths: list[tuple[str, ...]] = []

        def visit(node: str, path: tuple[str, ...]) -> None:
            if node == demand.target:
                paths.append(path)
                if len(paths) + path_count > MAX_PATHS:
                    raise ValueError('too many shortest paths')
                return
            for neighbor, name in graph.get(node, []):
                if distance.get(neighbor) == distance[node] - 1:
                    visit(neighbor, path + (name,))

        visit(demand.source, ())
        path_count += len(paths)
        # Distribute the remainder in units of the share's float spacing.
        # Keep integer units when float spacing would lose whole units.
        unit = math.ulp(demand.amount / len(paths))
        if isinstance(demand.amount, int):
            unit = min(1, unit)
        units_total = Fraction(demand.amount) // Fraction(unit)
        share, extra = divmod(units_total, len(paths))
        for index, path in enumerate(paths):
            units = share + (index < extra)
            if units:
                result.append(Allocation(demand.name, path, units * unit))
    return tuple(result)
