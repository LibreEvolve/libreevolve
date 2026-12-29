"""Deterministic greedy Chaitin–Briggs-style simplify/select allocator."""

from fractions import Fraction
from typing import TypedDict


class Move(TypedDict):
    source: str
    target: str
    weight: int


class AllocationInput(TypedDict):
    registers: int
    spill_costs: dict[str, int]
    interference: list[list[str]]
    moves: list[Move]


def allocate(case: AllocationInput) -> dict[str, int | None]:
    k = case["registers"]
    costs = case["spill_costs"]
    neighbors: dict[str, set[str]] = {name: set() for name in costs}
    for a, b in case["interference"]:
        neighbors[a].add(b)
        neighbors[b].add(a)
    preferences: dict[str, list[tuple[str, int]]] = {name: [] for name in costs}
    for move in case["moves"]:
        a, b, weight = move["source"], move["target"], move["weight"]
        preferences[a].append((b, weight))
        preferences[b].append((a, weight))

    remaining = set(costs)
    degree = {name: len(adjacent) for name, adjacent in neighbors.items()}
    stack: list[str] = []
    while remaining:
        low_degree = [name for name in remaining if degree[name] < k]
        if low_degree:
            chosen = min(low_degree, key=lambda name: (degree[name], name))
        else:
            # Mark a cheap potential spill, but still try coloring it on select.
            chosen = min(remaining, key=lambda name: (Fraction(costs[name], degree[name]), name))
        stack.append(chosen)
        remaining.remove(chosen)
        for adjacent in neighbors[chosen] & remaining:
            degree[adjacent] -= 1

    assignment: dict[str, int | None] = {}
    for name in reversed(stack):
        blocked = {assignment.get(adjacent) for adjacent in neighbors[name]}
        available = [color for color in range(k) if color not in blocked]
        rewards = [0] * k
        for peer, weight in preferences[name]:
            color = assignment.get(peer)
            if color is not None:
                rewards[color] += weight
        assignment[name] = min(available, key=lambda color: (-rewards[color], color), default=None)
    return assignment
