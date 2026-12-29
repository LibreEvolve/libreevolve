"""Deterministic set-associative cache simulation with per-way policy state.

The policy is called once per access with immutable snapshots of the current
access and its set only. It returns a way and one unsigned state value per way.
On a hit it must select the hit way; on a miss with free space it must select
the lowest numbered free way. Only a full-set miss permits a victim choice.
Every returned value is checked before the simulator changes the set. Policies
are trusted Python callables: this interface does not sandbox their own memory,
execution time, or side effects. Use a fresh policy for each independent trace.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Callable, Iterable


@dataclass(frozen=True)
class CacheConfig:
    sets: int
    ways: int
    line_size: int
    state_bits: int

    def __post_init__(self) -> None:
        for name in ("sets", "ways", "line_size", "state_bits"):
            value = getattr(self, name)
            minimum = 0 if name == "state_bits" else 1
            if type(value) is not int or value < minimum:
                raise ValueError(f"{name} must be an integer >= {minimum}")


@dataclass(frozen=True)
class Way:
    valid: bool
    tag: int | None
    state: int


@dataclass(frozen=True)
class Access:
    address: int
    line: int
    set_index: int
    tag: int
    hit_way: int | None


@dataclass(frozen=True)
class Decision:
    way: int
    states: tuple[int, ...]


@dataclass(frozen=True)
class Result:
    hits: int
    misses: int
    evictions: int

    @property
    def hit_rate(self) -> float:
        total = self.hits + self.misses
        return self.hits / total if total else 0.0


Policy = Callable[[Access, tuple[Way, ...]], Decision]


def simulate(trace: Iterable[int], config: CacheConfig, policy: Policy) -> Result:
    """Store only touched sets, with work per access linear in the way count."""
    sets: dict[int, tuple[Way, ...]] = {}
    hits = misses = evictions = 0
    for address in trace:
        if type(address) is not int or address < 0:
            raise ValueError("addresses must be nonnegative integers")
        line = address // config.line_size
        set_index = line % config.sets
        tag = line // config.sets
        ways = sets.get(set_index)
        if ways is None:
            ways = tuple(Way(False, None, 0) for _ in range(config.ways))
        hit = next((i for i, way in enumerate(ways)
                    if way.valid and way.tag == tag), None)
        free = next((i for i, way in enumerate(ways) if not way.valid), None)
        decision = policy(Access(address, line, set_index, tag, hit), ways)
        if (not isinstance(decision, Decision) or type(decision.way) is not int
                or not 0 <= decision.way < config.ways):
            raise ValueError("invalid policy decision or way")
        expected = hit if hit is not None else free
        if expected is not None and decision.way != expected:
            raise ValueError("policy must select the hit or first free way")
        states = decision.states
        if (not isinstance(states, tuple) or len(states) != config.ways
                or any(type(state) is not int or state < 0
                       or state.bit_length() > config.state_bits for state in states)):
            raise ValueError("invalid policy states or state bit budget exceeded")
        selected = decision.way
        sets[set_index] = tuple(
            Way(True, tag, states[i]) if i == selected
            else Way(way.valid, way.tag, states[i])
            for i, way in enumerate(ways)
        )
        if hit is not None:
            hits += 1
        else:
            misses += 1
            if free is None:
                evictions += 1
    return Result(hits, misses, evictions)


class LRU:
    """Exact LRU using per-way recency ranks, zero being most recent."""

    def __call__(self, access: Access, ways: tuple[Way, ...]) -> Decision:
        # Ranks 0..ways-1 require this many bits, including on cold accesses.
        # The simulator checks the returned states against the configured width.
        hit = access.hit_way
        free = next((i for i, way in enumerate(ways) if not way.valid), None)
        selected = hit if hit is not None else free
        if selected is None:
            selected = max(range(len(ways)), key=lambda i: ways[i].state)
        old_rank = ways[selected].state if hit is not None else len(ways)
        states = tuple(0 if i == selected else
                       way.state + 1 if way.valid and way.state < old_rank else way.state
                       for i, way in enumerate(ways))
        return Decision(selected, states)
