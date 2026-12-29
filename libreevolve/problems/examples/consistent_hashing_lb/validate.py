"""Synthetic weighted-key routing simulation and public benchmark verifier.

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
from collections.abc import Iterable, Iterator
from hashlib import blake2b
import json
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


def _requests(state: State, seed: int) -> Iterator[tuple[int, int, int]]:
    """Yield distinct keys with their demand and stable per-key routing seed."""
    weights: Counter[int] = Counter()
    for key, weight in state.trace:
        weights[key] += weight
    prefix = blake2b(f"{seed:x}:".encode("ascii"), digest_size=8)
    for key, weight in weights.items():
        digest = prefix.copy()
        digest.update(f"{key:x}".encode("ascii"))
        yield key, weight, int.from_bytes(digest.digest(), "big")


def simulate(assign_shard: Policy, states: tuple[State, ...], seed: int) -> Result:
    """Evaluate a policy; invalid output, overload or callback errors fail the run.

    The callback runs in-process and is not isolated from arbitrary side effects.
    Failure results contain no partial metrics or loads.
    """
    _check_states(states)
    all_loads = []
    ratios = []
    previous: dict[int, int] | None = None
    moved = comparable = 0
    for index, state in enumerate(states):
        capacities = dict(state.nodes)
        loads = dict.fromkeys(capacities, 0)
        assignments = {}
        for key, weight, policy_seed in _requests(state, seed):
            snapshot = [{"id": node, "capacity": capacity, "load": loads[node]}
                        for node, capacity in state.nodes]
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


class TraceCase(NamedTuple):
    seed: int
    skew: float
    removed: int

    def states(self) -> tuple[State, ...]:
        trace = generate_trace(self.seed, 64, 1024, self.skew)
        nodes = tuple((i, 512) for i in range(4))
        return membership_states(trace, nodes, (4, 512), self.removed)


TRAINING = (TraceCase(17, 0.6, 0), TraceCase(29, 0.9, 2), TraceCase(43, 1.1, 3))
Verdict = dict[str, object]


def _invalid(reason: str) -> Verdict:
    return {
        "is_valid": False, "routing_score": 0.0, "p99_load_imbalance": 0.0,
        "remapping_churn_fraction": 0.0, "outputs": {"reason": reason},
    }


def score_policy(policy: Policy, cases: Iterable[TraceCase]) -> Verdict:
    """Give each independent trace equal weight; never count cross-trace churn."""
    imbalance = churn = 0.0
    count = 0
    for case in cases:
        result = simulate(policy, case.states(), case.seed)
        if result.error is not None:
            return _invalid(f"trace {count}: {result.error}")
        imbalance += result.p99_load_imbalance
        churn += result.remapping_churn_fraction
        count += 1
    if not count:
        return _invalid("no traces")
    return {
        "is_valid": True,
        "routing_score": count / (imbalance + churn),
        "p99_load_imbalance": imbalance / count,
        "remapping_churn_fraction": churn / count,
        "outputs": {"reason": None, "trace_count": count},
    }


def evaluate(code: str) -> Verdict:
    """Search evaluates the callback directly, on public traces only."""
    namespace: dict[str, object] = {"__name__": "_libreevolve_candidate"}
    try:
        exec(compile(code, "<candidate>", "exec"), namespace)
    except Exception as exc:
        return _invalid(f"candidate load failed: {type(exc).__name__}")
    policy = namespace.get("assign_shard")
    if not callable(policy):
        return _invalid("missing assign_shard")
    return score_policy(policy, TRAINING)


ReferenceCase = dict[str, list[list[int]]]


def reference_cases(root: str) -> list[ReferenceCase]:
    """One JSON input per public trace for the single-argument CLI adapter."""
    cases = []
    for case in TRAINING:
        states = case.states()
        cases.append({
            "memberships": [[node for node, _ in state.nodes] for state in states],
            "nodes": [list(node) for node in states[1].nodes],  # includes the new node
            "requests": [list(row) for row in _requests(states[0], case.seed)],
        })
    return cases


def reference_score(root: str, cases: list[ReferenceCase], outputs: list[object]) -> Verdict:
    """Recompute loads and churn from node-id witnesses, never candidate metrics."""
    expected = reference_cases(root)
    # JSON distinguishes boolean and floating-point IDs from equal integers.
    if (
        cases != expected
        or json.dumps(cases, sort_keys=True) != json.dumps(expected, sort_keys=True)
        or type(outputs) is not list
        or len(outputs) != len(expected)
    ):
        return {"is_valid": False, "score": 0.0, "reason": "unexpected reference inputs"}
    choices: list[object] = []
    for case, row in zip(expected, outputs, strict=True):
        if type(row) is not list or len(row) != len(case["memberships"]) * len(case["requests"]):
            return {"is_valid": False, "score": 0.0, "reason": "wrong assignment count"}
        choices.extend(row)
    # Replay in the original trace, membership and first-appearance order.
    ids = iter(choices)
    verdict = score_policy(lambda key, nodes, seed: next(ids), TRAINING)
    return {"is_valid": verdict["is_valid"], "score": verdict["routing_score"],
            "p99_load_imbalance": verdict["p99_load_imbalance"],
            "remapping_churn_fraction": verdict["remapping_churn_fraction"]}
