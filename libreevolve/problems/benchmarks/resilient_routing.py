"""Bounded, offline routing experiments on explicit undirected networks.

Allocations are offered rates, not capacity-feasible flows. Each connected
commodity must allocate its entire demand over simple, live paths. An
unreachable commodity must allocate nothing. For each path, delivery is its
offered rate multiplied by the smallest capacity/load ratio on that path,
capped at one. This deterministic proportional bottleneck model is an
approximation, not a packet simulator or an optimal flow solver.

The equal-cost baseline splits equally across all minimum-hop paths; it
recomputes routes after failures. All limits apply to caller-supplied inputs,
including the number of enumerated paths and allocations.
"""
from __future__ import annotations

from collections import deque
from dataclasses import dataclass
from fractions import Fraction
from itertools import combinations
import math
import random
from typing import Callable

MAX_LINKS = 32
MAX_DEMANDS = 64
MAX_PATHS = 4096


@dataclass(frozen=True)
class Link:
    name: str
    u: str
    v: str
    capacity: float


@dataclass(frozen=True)
class Demand:
    name: str
    source: str
    target: str
    amount: float


@dataclass(frozen=True)
class Allocation:
    demand: str
    path: tuple[str, ...]
    amount: float


def _name(value: object) -> bool:
    return isinstance(value, str) and bool(value)


def _positive(value: object) -> bool:
    return (isinstance(value, (int, float)) and not isinstance(value, bool)
            and math.isfinite(value) and value > 0)


@dataclass(frozen=True)
class Network:
    links: tuple[Link, ...]
    demands: tuple[Demand, ...]

    def __post_init__(self) -> None:
        object.__setattr__(self, 'links', tuple(self.links))
        object.__setattr__(self, 'demands', tuple(self.demands))
        if len(self.links) > MAX_LINKS or len(self.demands) > MAX_DEMANDS:
            raise ValueError('network exceeds size limits')
        if any(not isinstance(x, Link) or not all(map(_name, (x.name, x.u, x.v)))
               or x.u == x.v or not _positive(x.capacity) for x in self.links):
            raise ValueError('invalid link')
        if len({x.name for x in self.links}) != len(self.links):
            raise ValueError('duplicate link name')
        if any(not isinstance(x, Demand) or not all(map(_name, (x.name, x.source, x.target)))
               or x.source == x.target or not _positive(x.amount) for x in self.demands):
            raise ValueError('invalid demand')
        if len({x.name for x in self.demands}) != len(self.demands):
            raise ValueError('duplicate demand name')
        try:
            total = math.fsum(x.amount for x in self.demands)
        except OverflowError as exc:
            raise ValueError('total demand is too large') from exc
        if not math.isfinite(total):
            raise ValueError('total demand is too large')


@dataclass(frozen=True)
class StateResult:
    max_utilization: float
    delivered_throughput: float
    disconnected: tuple[str, ...]


@dataclass(frozen=True)
class Evaluation:
    normal: StateResult
    scenarios: tuple[tuple[frozenset[str], StateResult], ...]
    worst_throughput: float


def _graph(network: Network, failed: frozenset[str]) -> dict[str, list[tuple[str, str]]]:
    if not failed <= {link.name for link in network.links}:
        raise ValueError('unknown failed link')
    graph: dict[str, list[tuple[str, str]]] = {}
    for link in network.links:
        if link.name not in failed:
            graph.setdefault(link.u, []).append((link.v, link.name))
            graph.setdefault(link.v, []).append((link.u, link.name))
    return graph


def _distances(graph: dict[str, list[tuple[str, str]]], start: str) -> dict[str, int]:
    distances = {start: 0}
    queue = deque([start])
    while queue:
        node = queue.popleft()
        for neighbor, _ in graph.get(node, []):
            if neighbor not in distances:
                distances[neighbor] = distances[node] + 1
                queue.append(neighbor)
    return distances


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
        # The demand is an exact multiple of the float spacing at the
        # share size. Split those units, giving earlier paths the extras.
        amount = float(demand.amount)
        unit = math.ulp(amount / len(paths))
        share, extra = divmod(int(amount / unit), len(paths))
        for index, path in enumerate(paths):
            units = share + (index < extra)
            if units:
                result.append(Allocation(demand.name, path, units * unit))
    return tuple(result)


def evaluate_state(network: Network, allocations: tuple[Allocation, ...],
                   failed: frozenset[str] = frozenset()) -> StateResult:
    """Validate all routes and conservation before calculating state metrics."""
    graph = _graph(network, failed)
    links = {link.name: link for link in network.links}
    demands = {d.name: d for d in network.demands}
    disconnected = tuple(d.name for d in network.demands
                         if d.target not in _distances(graph, d.source))
    if len(allocations) > MAX_PATHS:
        raise ValueError('too many allocations')
    loads: dict[str, list[float]] = {name: [] for name in links}
    totals: dict[str, list[float]] = {name: [] for name in demands}
    for allocation in allocations:
        if (not isinstance(allocation, Allocation) or allocation.demand not in demands
                or not _positive(allocation.amount) or not isinstance(allocation.path, tuple)
                or not allocation.path or len(allocation.path) > MAX_LINKS):
            raise ValueError('invalid allocation')
        demand = demands[allocation.demand]
        node = demand.source
        visited = {node}
        for name in allocation.path:
            if not isinstance(name, str) or name not in links or name in failed:
                raise ValueError('unknown or failed link')
            link = links[name]
            if node == link.u:
                node = link.v
            elif node == link.v:
                node = link.u
            else:
                raise ValueError('discontinuous path')
            if node in visited:
                raise ValueError('path contains a cycle')
            visited.add(node)
            loads[name].append(allocation.amount)
        if node != demand.target:
            raise ValueError('wrong path endpoint')
        totals[demand.name].append(allocation.amount)
    try:
        for demand in network.demands:
            total = math.fsum(totals[demand.name])
            expected = 0 if demand.name in disconnected else demand.amount
            if not math.isclose(total, expected, rel_tol=1e-9, abs_tol=0.0):
                raise ValueError('demand is not conserved')
        link_loads = {name: math.fsum(values) for name, values in loads.items()}
        utilization = {name: load / links[name].capacity for name, load in link_loads.items()}
        if any(not math.isfinite(value) for value in utilization.values()):
            raise ValueError('utilization is too large')
        # Keep products exact until the final rounding, including subnormal flows.
        delivered = float(sum((Fraction(a.amount) * Fraction(min(
            1.0, *(links[name].capacity / link_loads[name]
                   if link_loads[name] > links[name].capacity else 1.0
                   for name in a.path))) for a in allocations), Fraction()))
    except OverflowError as exc:
        raise ValueError('flow is too large') from exc
    return StateResult(max(utilization.values(), default=0.0), delivered, disconnected)


def failure_scenarios(network: Network, double_samples: int = 0,
                      seed: int = 0) -> tuple[frozenset[str], ...]:
    """Enumerate single failures and sample distinct unordered double failures."""
    if not isinstance(double_samples, int) or isinstance(double_samples, bool) or double_samples < 0:
        raise ValueError('double_samples must be a nonnegative integer')
    names = sorted(link.name for link in network.links)
    singles = [frozenset((name,)) for name in names]
    doubles = list(combinations(names, 2))
    chosen = random.Random(seed).sample(doubles, min(double_samples, len(doubles)))
    return tuple(singles + [frozenset(pair) for pair in chosen])


def evaluate(network: Network, policy: Callable[[Network, frozenset[str]], tuple[Allocation, ...]],
             double_samples: int = 0, seed: int = 0) -> Evaluation:
    """Evaluate normal operation and the requested failure scenarios."""
    normal = evaluate_state(network, policy(network, frozenset()))
    scenarios = tuple((failed, evaluate_state(network, policy(network, failed), failed))
                      for failed in failure_scenarios(network, double_samples, seed))
    worst = min((state.delivered_throughput for _, state in scenarios),
                default=normal.delivered_throughput)
    return Evaluation(normal, scenarios, worst)
