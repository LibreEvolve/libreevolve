"""Public API for bounded symbolic regression on caller-supplied samples.

The implementation lives alongside the example so a scaffolded validator
can use the same scorer without an installed package in its subprocess.
"""

from __future__ import annotations

from typing import Mapping, Sequence

from libreevolve.problems.examples.symbolic_regression.symbolic_expression import (
    MAX_DEPTH,
    MAX_EXPONENT,
    MAX_EXPRESSION_LENGTH,
    MAX_NODES,
    MAX_SAMPLES,
    ExpressionScore,
    evaluate_expression as _evaluate_expression,
    score_expression as _score_expression,
)

__all__ = [
    "MAX_DEPTH",
    "MAX_EXPONENT",
    "MAX_EXPRESSION_LENGTH",
    "MAX_NODES",
    "MAX_SAMPLES",
    "ExpressionScore",
    "evaluate_expression",
    "score_expression",
]


def evaluate_expression(expression: str, variables: Mapping[str, float]) -> float:
    """Evaluate one restricted expression with finite numeric variables."""
    return _evaluate_expression(expression, variables)


def score_expression(
    expression: str, samples: Sequence[tuple[Mapping[str, float], float]]
) -> ExpressionScore:
    """Return maximized negative RMSE and inverse expression-node count."""
    return _score_expression(expression, samples)
