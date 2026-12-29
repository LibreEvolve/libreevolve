"""Bounded SLSQP refinement for an already feasible circle packing.

This circle-only helper reuses the objective, bounds and separation
constraints from :mod:`nlp_baseline`. Every accepted candidate is checked by
the strict public circle-packing validator. Solver work is cooperative with
the elapsed-time budget; a native solver call can overrun that budget.
"""
from __future__ import annotations

import math
import time
from typing import Callable, Sequence

from libreevolve.problems.examples.circle_packing import validate


class _Deadline(Exception):
    """Internal signal used to stop callbacks after the cooperative deadline."""


def refine_circle_packing(
    circles: Sequence[Sequence[float]],
    *,
    maxiter: int = 200,
    budget_seconds: float = 5.0,
    clock: Callable[[], float] = time.monotonic,
) -> dict:
    """Refine a feasible 26-circle packing and return verified scores.

    The original is verified before optimization. A trial replaces the
    incumbent only when the validator accepts it and its verified sum of
    radii is strictly greater. Invalid, equal or lower-scoring trials leave
    the incumbent intact.
    """
    if (type(maxiter) is not int or maxiter < 1
            or isinstance(budget_seconds, bool)
            or not isinstance(budget_seconds, (int, float))
            or not math.isfinite(budget_seconds) or budget_seconds <= 0):
        raise ValueError("invalid iteration or elapsed-time limit")

    initial_verdict = validate.verify(circles)
    if not initial_verdict["is_valid"]:
        raise ValueError("input circles must be a valid 26-circle packing")
    original = [
        tuple(float.__float__(value) if isinstance(value, float) else float(value)
              for value in circle)
        for circle in circles
    ]
    before_score = initial_verdict["sum_radii"]
    incumbent = original
    incumbent_score = before_score

    # Keep SciPy and NumPy local, matching the baseline's optional import path.
    import numpy as np
    from scipy.optimize import minimize

    start = clock()
    deadline = start + budget_seconds

    def check_deadline() -> None:
        if clock() >= deadline:
            raise _Deadline

    def consider(vector) -> bool:
        nonlocal incumbent, incumbent_score
        check_deadline()
        trial = [tuple(float(value) for value in row)
                 for row in np.asarray(vector).reshape(-1, 3)]
        verdict = validate.verify(trial)
        check_deadline()
        if verdict["is_valid"] and verdict["sum_radii"] > incumbent_score:
            incumbent = trial
            incumbent_score = verdict["sum_radii"]
            return True
        return verdict["is_valid"]

    def objective(vector):
        check_deadline()
        return -np.sum(vector[2::3])

    def constraints(vector):
        check_deadline()
        packed = vector.reshape(-1, 3)
        x, y, radius = packed.T
        i, j = np.triu_indices(len(packed), 1)
        return np.concatenate((
            x - radius, 1 - x - radius,
            y - radius, 1 - y - radius,
            (x[i] - x[j]) ** 2 + (y[i] - y[j]) ** 2
            - (radius[i] + radius[j]) ** 2,
        ))

    termination_reason = "completed"
    try:
        check_deadline()
        result = minimize(
            objective,
            np.asarray(original, dtype=float).flatten(),
            method="SLSQP",
            bounds=[(0.0, 1.0), (0.0, 1.0), (1e-12, 0.5)] * validate.TARGET_CIRCLES,
            constraints=[{"type": "ineq", "fun": constraints}],
            callback=lambda vector: (check_deadline(), consider(vector)),
            options={"maxiter": maxiter},
        )
        check_deadline()
        trial_valid = consider(result.x)
        if not trial_valid:
            termination_reason = "invalid_trial"
        elif not result.success:
            termination_reason = "solver_failed"
    except _Deadline:
        termination_reason = "budget_exhausted"
    except Exception:
        termination_reason = "solver_failed"

    return {
        "circles": incumbent,
        "before_score": before_score,
        "after_score": incumbent_score,
        "termination_reason": termination_reason,
    }
