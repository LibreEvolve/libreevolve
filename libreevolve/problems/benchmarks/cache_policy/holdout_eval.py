"""Offline cache-policy scoring on separate synthetic trace splits."""
from __future__ import annotations

from dataclasses import dataclass
from random import Random
from typing import Callable, Literal

from .simulator import CacheConfig, LRU, Policy, Result, simulate


PolicyFactory = Callable[[], Policy]
Workload = Literal["streaming", "thrashing", "zipfian"]
_TRACE_CONFIG = CacheConfig(sets=4, ways=4, line_size=64, state_bits=8)


@dataclass(frozen=True)
class TraceScore:
    workload: Workload
    policy: Result
    lru: Result


@dataclass(frozen=True)
class SuiteScore:
    score: float
    traces: tuple[TraceScore, ...]


@dataclass(frozen=True)
class _Trace:
    workload: Workload
    addresses: tuple[int, ...]


def _make_traces(
    start: int, *, stream_length: int, conflict_lines: int, conflict_passes: int,
    zipf_lines: int, zipf_length: int, seed: int,
) -> tuple[_Trace, ...]:
    def trace(workload: Workload, lines: list[int] | range) -> _Trace:
        return _Trace(workload, tuple(line * _TRACE_CONFIG.line_size for line in lines))

    conflicts = [start + 256 + i * _TRACE_CONFIG.sets for i in range(conflict_lines)]
    weights = [1 / rank for rank in range(1, zipf_lines + 1)]
    popularity = Random(seed).choices(range(start + 512, start + 512 + zipf_lines),
                                      weights=weights, k=zipf_length)
    return (
        trace("streaming", range(start, start + stream_length)),
        trace("thrashing", conflicts * conflict_passes),
        trace("zipfian", popularity),
    )


def _evaluate(policy_factory: PolicyFactory, traces: tuple[_Trace, ...]) -> SuiteScore:
    results = tuple(
        TraceScore(trace.workload,
                   simulate(trace.addresses, _TRACE_CONFIG, policy_factory()),
                   simulate(trace.addresses, _TRACE_CONFIG, LRU()))
        for trace in traces
    )
    # Each nonempty trace starts with an empty cache, so its first access misses.
    score = sum(row.lru.misses for row in results) / sum(row.policy.misses for row in results)
    return SuiteScore(score, results)


def evaluate_development(policy_factory: PolicyFactory) -> SuiteScore:
    """Evaluate the development traces using one new policy per trace."""
    return _evaluate(policy_factory, _make_traces(
        0, stream_length=64, conflict_lines=5, conflict_passes=12,
        zipf_lines=24, zipf_length=192, seed=7102,
    ))


def evaluate_holdout(policy_factory: PolicyFactory) -> SuiteScore:
    """Evaluate a fixed policy on the separate held-out traces; do not tune on these."""
    return _evaluate(policy_factory, _make_traces(
        4097, stream_length=96, conflict_lines=6, conflict_passes=16,
        zipf_lines=32, zipf_length=256, seed=1864,
    ))
