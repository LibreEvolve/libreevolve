"""Offline, synthetic three-tier placement for caller-supplied traces.

Each arrival has an integer tick and immutable features: size in bytes,
integer read and write operations per tick, and a positive lifetime in ticks.
It occupies its chosen tier over [arrival, arrival + ttl). Expirations are
reclaimed before arrivals at that tick; simultaneous arrivals retain input
order. There are no migrations, queues, bandwidth limits, or device samples.
Every operation over the lifetime has its tier's fixed latency in microseconds.
Writes additionally generate size_bytes * write_freq * ttl logical bytes,
multiplied by the tier's synthetic write-amplification factor for physical
bytes. The nearest-rank 95th percentile is weighted by operation counts.
Write amplification is physical/logical write bytes (zero with no writes).
Combined cost is p95 latency in microseconds plus 1 microsecond times the
write-amplification ratio; lower is better. Empty operation sets have p95 zero.
The coefficient is a synthetic choice, not a measurement or a universal cost.

The policy receives (features, free_bytes, tier_specs), all immutable, and
returns an integer index. Invalid input or placements raise ValueError; policy
exceptions propagate. This is an in-process simulator, not a sandbox for
untrusted policies. The example uses fixed workloads; callers of simulate
may also supply their own traces and tier parameters.
"""
from __future__ import annotations

from dataclasses import dataclass
import heapq
import json
import math
from pathlib import Path
import sys
from types import CodeType, ModuleType
from typing import Callable, Iterable


@dataclass(frozen=True)
class ObjectFeatures:
    size_bytes: int
    read_freq: int
    write_freq: int
    ttl: int


@dataclass(frozen=True)
class TierSpec:
    name: str
    capacity_bytes: int
    latency_us: float
    write_amplification: float


@dataclass(frozen=True)
class TraceEntry:
    tick: int
    features: ObjectFeatures


@dataclass(frozen=True)
class SimulationResult:
    placements: tuple[int, ...]
    tail_latency_us: float
    write_amplification: float
    combined_cost: float


Policy = Callable[[ObjectFeatures, tuple[int, ...], tuple[TierSpec, ...]], int]


def _integer(value: object, minimum: int) -> bool:
    return type(value) is int and value >= minimum


def _nonnegative_finite(value: object) -> bool:
    if type(value) not in (int, float):
        return False
    try:
        return value >= 0 and math.isfinite(value)
    except OverflowError:
        return False


def simulate(trace: Iterable[TraceEntry], tier_specs: Iterable[TierSpec],
             select_tier: Policy) -> SimulationResult:
    """Score an ordered explicit trace, rejecting malformed or infeasible input."""
    specs = tuple(tier_specs)
    entries = tuple(trace)
    if len(specs) != 3 or any(
        type(s) is not TierSpec or type(s.name) is not str or not s.name
        or not _integer(s.capacity_bytes, 0)
        or not _nonnegative_finite(s.latency_us)
        or not _nonnegative_finite(s.write_amplification)
        for s in specs
    ):
        raise ValueError("expected three valid tier specifications")
    previous_tick = 0
    for entry in entries:
        if type(entry) is not TraceEntry or not _integer(entry.tick, 0) or entry.tick < previous_tick:
            raise ValueError("trace ticks must be nonnegative and ordered")
        previous_tick = entry.tick
        f = entry.features
        if type(f) is not ObjectFeatures or not _integer(f.size_bytes, 1):
            raise ValueError("invalid object size or features")
        if f.size_bytes > max(s.capacity_bytes for s in specs):
            raise ValueError("object size exceeds every tier capacity")
        if not _integer(f.ttl, 1) or not _integer(f.read_freq, 0) or not _integer(f.write_freq, 0):
            raise ValueError("invalid object frequencies or ttl")

    free = [s.capacity_bytes for s in specs]
    expiry: list[tuple[int, int, int, int]] = []
    placements: list[int] = []
    latency_counts: dict[float, int] = {}
    logical_bytes = 0
    physical_terms: list[float] = []
    for sequence, entry in enumerate(entries):
        while expiry and expiry[0][0] <= entry.tick:
            _, _, tier, size = heapq.heappop(expiry)
            free[tier] += size
        f = entry.features
        tier = select_tier(f, tuple(free), specs)
        if type(tier) is not int or not 0 <= tier < len(specs):
            raise ValueError("invalid tier index")
        if f.size_bytes > free[tier]:
            raise ValueError("placement exceeds remaining capacity")
        free[tier] -= f.size_bytes
        heapq.heappush(expiry, (entry.tick + f.ttl, sequence, tier, f.size_bytes))
        placements.append(tier)
        spec = specs[tier]
        count = (f.read_freq + f.write_freq) * f.ttl
        latency_counts[spec.latency_us] = latency_counts.get(spec.latency_us, 0) + count
        written = f.size_bytes * f.write_freq * f.ttl
        logical_bytes += written
        try:
            physical_terms.append(written * spec.write_amplification)
        except OverflowError as exc:
            raise ValueError("write accounting exceeds numeric range") from exc

    total = sum(latency_counts.values())
    rank = (95 * total + 99) // 100
    tail = 0.0
    if total:
        accumulated = 0
        for latency, count in sorted(latency_counts.items()):
            accumulated += count
            if accumulated >= rank:
                tail = latency
                break
    try:
        amplification = math.fsum(physical_terms) / logical_bytes if logical_bytes else 0.0
        cost = tail + amplification
    except OverflowError as exc:
        raise ValueError("cost exceeds numeric range") from exc
    if not math.isfinite(amplification) or not math.isfinite(cost):
        raise ValueError("cost exceeds numeric range")
    return SimulationResult(tuple(placements), tail, amplification, cost)


# Workload rows: arrival tick, size in bytes, reads/tick, writes/tick, ttl.
Trace = tuple[TraceEntry, ...]
Metrics = dict[str, float | bool]


def _trace(rows: Iterable[Iterable[int]]) -> Trace:
    return tuple(TraceEntry(tick, ObjectFeatures(size, reads, writes, ttl))
                 for tick, size, reads, writes, ttl in rows)


def training_cases() -> tuple[Trace, ...]:
    """Staggered arrivals with cold prefixes, sustained writes and tier reuse."""
    return (
        _trace([
            (0, 8, 1, 0, 8), (1, 8, 1, 0, 7), (2, 8, 120, 0, 3),
            (3, 4, 2, 32, 4), (5, 8, 150, 1, 3), (7, 4, 0, 28, 2),
        ]),
        _trace([
            (0, 8, 2, 45, 5), (1, 8, 110, 0, 4), (2, 6, 1, 0, 6),
            (4, 4, 0, 1, 3), (5, 6, 1, 40, 3), (6, 8, 125, 0, 2),
        ]),
        _trace([
            (0, 6, 0, 1, 9), (1, 6, 1, 0, 8), (2, 4, 95, 0, 4),
            (3, 4, 105, 0, 3), (4, 6, 1, 15, 4), (6, 8, 140, 0, 3),
        ]),
    )


def _run_trace(program: CodeType, trace: Trace) -> SimulationResult:
    # Dataclasses resolve postponed annotations through the defining module.
    name = "_candidate"
    module = ModuleType(name)
    # The fresh module also serves as a sentinel for an absent entry.
    previous = sys.modules.get(name, module)
    sys.modules[name] = module
    try:
        exec(program, module.__dict__)  # noqa: S102
        policy = module.__dict__.get("select_tier")
        if not callable(policy):
            raise ValueError("missing select_tier")
        tiers = (
            TierSpec("NVMe", 8, 1.0, 2.5),
            TierSpec("SSD", 12, 5.0, 1.25),
            TierSpec("HDD", 32, 14.0, 1.0),
        )
        return simulate(trace, tiers, policy)
    finally:
        if previous is module:
            sys.modules.pop(name, None)
        else:
            sys.modules[name] = previous


def _evaluate(code: str, cases: tuple[Trace, ...]) -> Metrics:
    try:
        program = compile(code, "<candidate>", "exec")
        results = [_run_trace(program, trace) for trace in cases]
    except (Exception, SystemExit):
        # A failed placement invalidates the entire policy, even on the last tick.
        return {"negative_cost": -16.5, "tail_latency_us": 14.0,
                "write_amplification": 2.5, "is_valid": False}
    count = len(results)
    return {
        "negative_cost": -math.fsum(r.combined_cost for r in results) / count,
        "tail_latency_us": math.fsum(r.tail_latency_us for r in results) / count,
        "write_amplification": math.fsum(r.write_amplification for r in results) / count,
        "is_valid": True,
    }


def evaluate(code: str) -> Metrics:
    """Search fitness uses only the staggered training traces."""
    return _evaluate(code, training_cases())


def evaluate_holdout(code: str) -> Metrics:
    """Explicit post-search report for a frozen policy on simultaneous bursts."""
    path = Path(__file__).parent / "held_out" / "bursts.json"
    workloads = json.loads(path.read_text(encoding="utf-8"))
    return _evaluate(code, tuple(_trace(rows) for rows in workloads))
