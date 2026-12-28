"""Standalone, synthetic weighted-key routing simulation.

A trace contains (integer key, positive integer request weight) pairs. Repeated
requests are combined and each distinct key is routed once per membership
state, in first-appearance order. Load is the sum of its request weights.
Node snapshots are fresh lists of dictionaries with id, capacity and load.
The callback receives (key, snapshot, deterministic_seed) and returns a node id.
For a given simulation seed, each key gets the same 64-bit seed across
membership states and trace orders.
Each state's total capacity must not exceed int(sys.float_info.max), so that
relative utilization remains representable as a float.

For every state, divide each node's utilization (load / capacity) by the
cluster's aggregate utilization (total load / total capacity); an idle state
contributes zero for every node. The reported p99 is the nearest-rank 99th
percentile of these per-node ratios pooled across states. Churn is the number
of changed assignments divided by the number of comparable distinct keys,
summed over adjacent states; it is zero when there are no comparable keys.
No network, held-out data, or candidate execution sandbox is provided here.
"""
from __future__ import annotations

from collections import Counter
from hashlib import blake2b
from math import ceil, isfinite
from random import Random
import sys
from typing import Callable, NamedTuple


class State(NamedTuple):
    nodes: tuple[tuple[int, int], ...]  # (id, capacity)
    trace: tuple[tuple[int, int], ...]  # (key, weight)


class Result(NamedTuple):
    loads: tuple[tuple[tuple[int, int], ...], ...]
    p99_load_imbalance: float
    remapping_churn_fraction: float
    error: str | None


Policy = Callable[[int, list[dict[str, int]], int], object]
MAX_NODES = 1024
MAX_REQUESTS = 100_000
MAX_STATES = 100
MAX_TOTAL_CAPACITY = int(sys.float_info.max)


def _check_states(states: tuple[State, ...]) -> None:
    if not 1 <= len(states) <= MAX_STATES:
        raise ValueError("invalid state count")
    for state in states:
        if not 1 <= len(state.nodes) <= MAX_NODES or len(state.trace) > MAX_REQUESTS:
            raise ValueError("invalid node or request count")
        ids = set()
        for node, capacity in state.nodes:
            if type(node) is not int or type(capacity) is not int or capacity <= 0 or node in ids:
                raise ValueError("nodes need unique integer ids and positive integer capacities")
            ids.add(node)
        if sum(capacity for _, capacity in state.nodes) > MAX_TOTAL_CAPACITY:
            raise ValueError("total capacity exceeds maximum")
        for key, weight in state.trace:
            if type(key) is not int or type(weight) is not int or weight <= 0:
                raise ValueError("keys and positive weights must be integers")


def generate_trace(seed: int, key_count: int, request_count: int,
                   skew: float = 1.0) -> tuple[tuple[int, int], ...]:
    """Generate bounded unit-weight requests with Zipf rank weights, locally seeded."""
    if (type(key_count) is not int or not 1 <= key_count <= MAX_REQUESTS
            or type(request_count) is not int or not 0 <= request_count <= MAX_REQUESTS
            or not isinstance(skew, (int, float)) or not isfinite(skew) or not 0 <= skew <= 10):
        raise ValueError("invalid trace parameters")
    rng = Random(seed)
    weights = [1.0 / rank ** skew for rank in range(1, key_count + 1)]
    return tuple((key, 1) for key in rng.choices(range(key_count), weights, k=request_count))


def membership_states(trace: tuple[tuple[int, int], ...],
                      nodes: tuple[tuple[int, int], ...],
                      added: tuple[int, int], removed: int) -> tuple[State, ...]:
    """Build initial, add-one, remove-one states over the same trace."""
    if removed not in {node for node, _ in nodes}:
        raise ValueError("removed node must initially exist")
    states = (State(nodes, trace), State(nodes + (added,), trace),
              State(tuple(n for n in nodes + (added,) if n[0] != removed), trace))
    _check_states(states)
    return states


def simulate(assign_shard: Policy, states: tuple[State, ...], seed: int) -> Result:
    """Evaluate a policy; invalid output, overload or callback errors fail the run.

    The callback runs in-process and is not isolated from arbitrary side effects.
    Failure results contain no partial metrics or loads.
    """
    _check_states(states)
    seed_prefix = blake2b(f"{seed:x}:".encode("ascii"), digest_size=8)
    all_loads = []
    ratios = []
    previous: dict[int, int] | None = None
    moved = comparable = 0
    for index, state in enumerate(states):
        capacities = dict(state.nodes)
        loads = dict.fromkeys(capacities, 0)
        weights: Counter[int] = Counter()
        for key, weight in state.trace:
            weights[key] += weight
        assignments = {}
        for key, weight in weights.items():
            snapshot = [{"id": node, "capacity": capacity, "load": loads[node]}
                        for node, capacity in state.nodes]
            digest = seed_prefix.copy()
            digest.update(f"{key:x}".encode("ascii"))
            policy_seed = int.from_bytes(digest.digest(), "big")
            try:
                choice = assign_shard(key, snapshot, policy_seed)
            except Exception as exc:
                return Result((), 0.0, 0.0, f"state {index}: callback failed: {type(exc).__name__}")
            if type(choice) is not int or choice not in capacities:
                return Result((), 0.0, 0.0, f"state {index}: nonexistent node")
            loads[choice] += weight
            if loads[choice] > capacities[choice]:
                return Result((), 0.0, 0.0, f"state {index}: capacity exceeded")
            assignments[key] = choice
        if previous is not None:
            common = previous.keys() & assignments.keys()
            comparable += len(common)
            moved += sum(previous[key] != assignments[key] for key in common)
        previous = assignments
        all_loads.append(tuple(loads.items()))
        total_load = sum(loads.values())
        total_capacity = sum(capacities.values())
        ratios.extend(loads[node] * total_capacity / (capacity * total_load) if total_load else 0.0
                      for node, capacity in state.nodes)
    ratios.sort()
    return Result(tuple(all_loads), ratios[ceil(0.99 * len(ratios)) - 1],
                  moved / comparable if comparable else 0.0, None)
