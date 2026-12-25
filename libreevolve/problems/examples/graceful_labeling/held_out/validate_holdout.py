"""Evaluate larger graphs independently of the search and CLI reference cases."""

from __future__ import annotations

from collections.abc import Callable

from libreevolve.problems.examples.graceful_labeling.validate import Graph, score_solver


def held_out_cases() -> list[Graph]:
    """Larger path, caterpillar and complete bipartite cases."""
    return [
        {"vertices": 17, "edges": [[i, i + 1] for i in range(16)]},
        {
            "vertices": 18,
            "edges": [[i, i + 1] for i in range(7)]
            + [[(i * 3) % 8, 8 + i] for i in range(10)],
        },
        {"vertices": 9, "edges": [[u, v] for u in range(4) for v in range(4, 9)]},
    ]


def evaluate_holdout(solve: Callable[[Graph], object]) -> dict:
    """Score an explicitly supplied solver on the held-out split."""
    return score_solver(solve, held_out_cases())
