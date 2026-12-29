"""Offline training and explicit post-search reporting for synthetic routing."""
from __future__ import annotations

import json
from pathlib import Path

if __package__:
    from . import routing_simulator as sim
else:  # The engine loads a scaffold's validate.py as a standalone module.
    import routing_simulator as sim


DOUBLE_SAMPLES = 8
TOTAL_TRAFFIC = 24


def _network(links: dict[str, int], demands: list[tuple[str, str, int]]) -> sim.Network:
    # Fixtures use one-letter sites and name a link by its two endpoints.
    return sim.Network(
        tuple(sim.Link(name, name[0], name[1], capacity) for name, capacity in links.items()),
        tuple(sim.Demand(f'd{i}', u, v, amount) for i, (u, v, amount) in enumerate(demands)),
    )


def training_cases() -> tuple[sim.Network, ...]:
    """Two small ISP-like networks: a single-homed customer and a dual-homed mesh."""
    return (
        _network(
            {'ab': 9, 'ac': 14, 'bc': 8, 'bd': 12, 'cd': 7, 'de': 12, 'ce': 9, 'bf': 8},
            [('a', 'e', 10), ('d', 'a', 8), ('f', 'e', 6)],
        ),
        _network(
            {'ab': 6, 'ag': 12, 'bc': 8, 'bd': 9, 'cd': 12, 'ce': 7,
             'de': 10, 'df': 9, 'ef': 12, 'fg': 8, 'gd': 9},
            [('a', 'd', 9), ('b', 'f', 7), ('g', 'c', 5), ('e', 'a', 3)],
        ),
    )


def holdout_cases() -> tuple[sim.Network, ...]:
    """Only the bundled reporting API reads these fixtures, never the scaffold."""
    path = Path(__file__).with_name('held_out') / 'topologies.json'
    return tuple(_network(row['links'], row['demands'])
                 for row in json.loads(path.read_text(encoding='utf-8')))


def _allocations(output: object) -> tuple[sim.Allocation, ...]:
    if type(output) not in (list, tuple) or len(output) > sim.MAX_PATHS:
        raise ValueError('invalid allocation collection')
    result = []
    for row in output:
        if type(row) is not tuple or len(row) != 3:
            raise ValueError('invalid allocation row')
        name, path, amount = row
        if (type(name) is not str or type(path) is not tuple or len(path) > sim.MAX_LINKS
                or any(type(link) is not str for link in path) or type(amount) not in (int, float)):
            raise ValueError('invalid allocation fields')
        result.append(sim.Allocation(name, path, amount))
    return tuple(result)


def _metrics(peak: float, worst: float, quality: float, reason: str | None) -> dict:
    return {'is_valid': reason is None, 'max_utilization': peak, 'worst_throughput': worst,
            'quality': quality, 'outputs': {'reason': reason}}


def _evaluate(code: str, cases: tuple[sim.Network, ...]) -> dict:
    # A minimum of absolute throughput is comparable only at the same offered load.
    if not cases or any(sum(d.amount for d in case.demands) != TOTAL_TRAFFIC for case in cases):
        raise ValueError('expected networks with 24 units of demand each')
    namespace: dict[str, object] = {'__name__': '_routing_candidate'}
    try:
        exec(compile(code, '<candidate>', 'exec'), namespace)  # noqa: S102
    except (Exception, SystemExit):
        return _metrics(0, 0, 0, 'candidate_load_failed')
    route = namespace.get('route')
    if not callable(route):
        return _metrics(0, 0, 0, 'missing_route')

    def policy(network: sim.Network, failed: frozenset[str]) -> tuple[sim.Allocation, ...]:
        # Expose only immutable primitives, not the scorer's network or mutable state.
        links = tuple((x.name, x.u, x.v, x.capacity) for x in network.links)
        demands = tuple((d.name, d.source, d.target, d.amount) for d in network.demands)
        return _allocations(route(links, demands, failed))

    try:
        results = [sim.evaluate(case, policy, double_samples=DOUBLE_SAMPLES, seed=683 + index)
                   for index, case in enumerate(cases)]
    except (Exception, SystemExit):
        return _metrics(0, 0, 0, 'invalid_routing')
    peak = max(r.normal.max_utilization for r in results)
    worst = min(r.worst_throughput for r in results)
    return _metrics(peak, worst, 0.5 * (1 / (1 + peak) + worst / TOTAL_TRAFFIC), None)


def evaluate(code: str) -> dict:
    """Search scores only the public networks."""
    return _evaluate(code, training_cases())


def evaluate_holdout(code: str) -> dict:
    """Report on a frozen policy separately, never for selection or stopping."""
    return _evaluate(code, holdout_cases())
