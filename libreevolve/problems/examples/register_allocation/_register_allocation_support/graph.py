"""Scoring for small, explicit synthetic register-interference graphs.

Each live range lists the nonnegative integer execution weights of its uses
and definitions. Spilling it costs their sum. A move has its own execution
weight; it saves that weight only when both endpoints occupy the same physical
register. Move pairs and interference pairs are undirected and unique.
This module does not infer liveness, CFGs, or execution weights.
"""

from dataclasses import dataclass
from typing import Mapping

MAX_RANGES = 256
MAX_ACCESSES = 4096


@dataclass(frozen=True)
class LiveRange:
    name: str
    access_weights: tuple[int, ...]


@dataclass(frozen=True)
class Move:
    source: str
    target: str
    weight: int


@dataclass(frozen=True)
class Graph:
    ranges: tuple[LiveRange, ...]
    interference: tuple[tuple[str, str], ...]
    moves: tuple[Move, ...]


@dataclass(frozen=True)
class Score:
    spill_cost: int
    move_savings: int
    total_cost: int


def _validate(graph: Graph, registers: int) -> dict[str, LiveRange]:
    if type(registers) is not int or registers not in (4, 8, 12):
        raise ValueError("register count must be 4, 8, or 12")
    if not isinstance(graph, Graph):
        raise ValueError("expected a graph")
    if not isinstance(graph.ranges, (tuple, list)) or len(graph.ranges) > MAX_RANGES:
        raise ValueError("invalid range collection")
    ranges = {}
    access_count = 0
    for live in graph.ranges:
        if not isinstance(live, LiveRange) or not isinstance(live.name, str) or not live.name:
            raise ValueError("invalid live range")
        if live.name in ranges:
            raise ValueError("duplicate live range")
        if not isinstance(live.access_weights, (tuple, list)):
            raise ValueError("invalid access weights")
        access_count += len(live.access_weights)
        if access_count > MAX_ACCESSES or any(type(w) is not int or w < 0 for w in live.access_weights):
            raise ValueError("invalid access weights")
        ranges[live.name] = live

    def pair(a: str, b: str) -> tuple[str, str]:
        if not isinstance(a, str) or not isinstance(b, str) or a not in ranges or b not in ranges or a == b:
            raise ValueError("edge has unknown or identical endpoints")
        return tuple(sorted((a, b)))

    if not isinstance(graph.interference, (tuple, list)) or not isinstance(graph.moves, (tuple, list)):
        raise ValueError("invalid edge collection")
    max_edges = len(ranges) * (len(ranges) - 1) // 2
    if len(graph.interference) > max_edges or len(graph.moves) > max_edges:
        raise ValueError("too many edges")
    seen = set()
    for edge in graph.interference:
        if not isinstance(edge, (tuple, list)) or len(edge) != 2:
            raise ValueError("invalid interference edge")
        key = pair(*edge)
        if key in seen:
            raise ValueError("duplicate interference edge")
        seen.add(key)
    seen = set()
    for move in graph.moves:
        if not isinstance(move, Move) or type(move.weight) is not int or move.weight < 0:
            raise ValueError("invalid move")
        key = pair(move.source, move.target)
        if key in seen:
            raise ValueError("duplicate move edge")
        seen.add(key)
    return ranges


def score_assignment(graph: Graph, registers: int, assignment: Mapping[str, int | None]) -> Score:
    """Validate a complete allocation, then return exact, separate cost terms.

    Registers are zero-based; None denotes a spill. The total is spill cost
    minus savings, and can be negative. No assignment or graph is mutated.
    """
    ranges = _validate(graph, registers)
    if not isinstance(assignment, Mapping) or set(assignment) != set(ranges):
        raise ValueError("assignment must cover exactly the graph's ranges")
    for value in assignment.values():
        if value is not None and (type(value) is not int or not 0 <= value < registers):
            raise ValueError("invalid register index")
    for a, b in graph.interference:
        if assignment[a] is not None and assignment[a] == assignment[b]:
            raise ValueError("interfering ranges share a register")
    spill = sum(sum(live.access_weights) for name, live in ranges.items() if assignment[name] is None)
    savings = sum(move.weight for move in graph.moves
                  if assignment[move.source] is not None
                  and assignment[move.source] == assignment[move.target])
    return Score(spill, savings, spill - savings)


def greedy_assignment(graph: Graph, registers: int) -> dict[str, int | None]:
    """Assign expensive ranges first, breaking ties by degree then name."""
    ranges = _validate(graph, registers)
    neighbors: dict[str, set[str]] = {name: set() for name in ranges}
    for a, b in graph.interference:
        neighbors[a].add(b)
        neighbors[b].add(a)
    order = sorted(ranges, key=lambda name: (-sum(ranges[name].access_weights), -len(neighbors[name]), name))
    result: dict[str, int | None] = {}
    for name in order:
        used = {result[n] for n in neighbors[name] if n in result}
        result[name] = next((r for r in range(registers) if r not in used), None)
    return result
