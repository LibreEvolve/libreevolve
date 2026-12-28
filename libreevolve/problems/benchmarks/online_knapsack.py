"""Bounded online 0/1 knapsack simulation and independent exact scoring.

Items have positive integer weights and nonnegative integer values. A policy is
called once per item with only that item, remaining and original capacity, and
its zero-based index. The policy may retain its own state. It must return a
bool, and accepting an item that does not fit raises ValueError.

The scorer assigns ratio 1.0 when OPT is zero: both feasible solutions then
have value zero. Ratios describe only the supplied streams; no holdout or
isolation of untrusted policies is provided here.
"""
from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass
from math import fsum

MAX_CAPACITY = 10_000
MAX_ITEMS = 1_000
MAX_STREAMS = 100

Item = tuple[int, int]
Policy = Callable[[int, int, int, int, int], bool]


@dataclass(frozen=True)
class CompetitiveRatios:
    """Per-stream ratios in input order and their worst and arithmetic mean."""

    ratios: tuple[float, ...]
    worst_ratio: float
    mean_ratio: float


def _capacity(capacity: int) -> None:
    if type(capacity) is not int:
        raise TypeError("capacity must be an integer")
    if not 0 <= capacity <= MAX_CAPACITY:
        raise ValueError("capacity is outside the supported range")


def _items(items: Sequence[Item]) -> tuple[Item, ...]:
    if not isinstance(items, (list, tuple)):
        raise TypeError("items must be a list or tuple")
    if len(items) > MAX_ITEMS:
        raise ValueError("too many items")
    checked = []
    for item in items:
        if not isinstance(item, (list, tuple)) or len(item) != 2:
            raise ValueError("each item must contain weight and value")
        weight, value = item
        if type(weight) is not int or type(value) is not int:
            raise TypeError("weights and values must be integers")
        if weight <= 0 or value < 0:
            raise ValueError("weights must be positive and values nonnegative")
        checked.append((weight, value))
    return tuple(checked)


def _optimum(items: tuple[Item, ...], capacity: int) -> int:
    # Descending capacities ensure each item is used at most once.
    best = [0] * (capacity + 1)
    for weight, value in items:
        for available in range(capacity, weight - 1, -1):
            best[available] = max(best[available], best[available - weight] + value)
    return best[capacity]


def offline_optimum(items: Sequence[Item], capacity: int) -> int:
    """Return the exact 0/1 optimum using integer dynamic programming."""
    _capacity(capacity)
    return _optimum(_items(items), capacity)


def _simulate(items: tuple[Item, ...], capacity: int, decide_accept: Policy) -> int:
    remaining = capacity
    total_value = 0
    for step, (weight, value) in enumerate(items):
        decision = decide_accept(weight, value, remaining, capacity, step)
        if type(decision) is not bool:
            raise TypeError("policy decisions must be bool")
        if decision:
            if weight > remaining:
                raise ValueError("accepted item exceeds remaining capacity")
            remaining -= weight
            total_value += value
    return total_value


def simulate(items: Sequence[Item], capacity: int, decide_accept: Policy) -> int:
    """Simulate irrevocable decisions, returning the accepted value."""
    _capacity(capacity)
    return _simulate(_items(items), capacity, decide_accept)


def evaluate_streams(
    streams: Sequence[Sequence[Item]], capacity: int, decide_accept: Policy
) -> CompetitiveRatios:
    """Score supplied streams; the caller controls policy state across streams."""
    _capacity(capacity)
    if not isinstance(streams, (list, tuple)):
        raise TypeError("streams must be a list or tuple")
    if not 1 <= len(streams) <= MAX_STREAMS:
        raise ValueError("stream count is outside the supported range")
    checked = tuple(_items(stream) for stream in streams)
    ratios = []
    for stream in checked:
        optimum = _optimum(stream, capacity)
        online = _simulate(stream, capacity, decide_accept)
        ratios.append(online / optimum if optimum else 1.0)
    return CompetitiveRatios(tuple(ratios), min(ratios), fsum(ratios) / len(ratios))
