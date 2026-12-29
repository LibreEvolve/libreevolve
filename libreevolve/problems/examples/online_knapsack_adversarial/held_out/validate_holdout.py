"""Separate reporting fixtures for a frozen online-knapsack policy."""

from __future__ import annotations

from libreevolve.problems.examples.online_knapsack_adversarial.validate import (
    Metrics,
    Streams,
    score_candidate,
)

_HOLDOUT_STREAMS: Streams = (
    ((4, 8),) * 6 + ((4, 20),) * 6 + ((4, 80),) * 6,
    ((2, 4), (6, 12)) * 3 + ((5, 55), (3, 54)) * 3,
    ((5, 15), (3, 9)) * 3,
)


def held_out_streams() -> Streams:
    return _HOLDOUT_STREAMS


def evaluate_holdout(code: str) -> Metrics:
    """Report competitive ratios on the separate split, never search fitness."""
    return score_candidate(code, held_out_streams())
