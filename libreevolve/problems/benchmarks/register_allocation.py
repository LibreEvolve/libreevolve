"""Standalone API for the synthetic register-allocation scoring kernel."""

from libreevolve.problems.examples.register_allocation._register_allocation_support.graph import (
    MAX_ACCESSES,
    MAX_RANGES,
    Graph,
    LiveRange,
    Move,
    Score,
    greedy_assignment,
    score_assignment,
)

__all__ = [
    "MAX_ACCESSES", "MAX_RANGES", "Graph", "LiveRange", "Move", "Score",
    "greedy_assignment", "score_assignment",
]
