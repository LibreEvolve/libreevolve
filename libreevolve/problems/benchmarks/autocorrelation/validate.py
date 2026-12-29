"""Exact evaluator for the C1, C2 and signed C3 autocorrelation objectives."""

from fractions import Fraction
import re

from libreevolve.problems.benchmarks.autocorrelation.knots import (
    MAX_INTERVALS,
    self_convolution,
)


def _invalid() -> dict[str, float | bool]:
    return {"objective": 0.0, "is_valid": False}


def _candidate_values(code: str) -> tuple[str, tuple[Fraction, ...]]:
    """Run the seed API and require a finite literal rational witness."""
    namespace: dict[str, object] = {}
    exec(compile(code, "<candidate>", "exec"), namespace)  # noqa: S102
    mode_fn = namespace["mode"]
    heights_fn = namespace["heights"]
    if not callable(mode_fn) or not callable(heights_fn):
        raise ValueError("missing candidate functions")
    mode = mode_fn()
    if type(mode) is not str or mode not in {"C1", "C2", "C3"}:
        raise ValueError("invalid mode")
    raw = heights_fn()
    if type(raw) not in (list, tuple) or not 1 <= len(raw) <= MAX_INTERVALS:
        raise ValueError("invalid heights")
    values: list[Fraction] = []
    for value in raw:
        if type(value) is int:
            values.append(Fraction(value))
        elif type(value) is str and re.fullmatch(r"[+-]?\d+(?:/[1-9]\d*)?", value):
            values.append(Fraction(value))
        else:
            raise ValueError("heights must be integer or rational strings")
    return mode, tuple(values)


def evaluate(code: str) -> dict[str, float | bool]:
    """Score a normalized equal-interval step function on [-1/4, 1/4].

    C1 minimizes ||f*f||_infinity; C2 maximizes ||f*f||_2 squared;
    C3 minimizes ||f*f||_1. The returned objective is direction-aligned with
    the declared maximize metric: negative for C1 and C3, positive for C2.
    Exact fractions are retained until the finite reporting value is formed.
    """
    try:
        mode, heights = _candidate_values(code)
        allow_negative = mode == "C3"
        if not allow_negative and any(height < 0 for height in heights):
            return _invalid()
        conv = self_convolution(heights, allow_negative=allow_negative)
        raw_objective = {
            "C1": conv.sup_abs,
            "C2": conv.integral_square,
            "C3": conv.integral_abs,
        }[mode]
        objective = raw_objective if mode == "C2" else -raw_objective
        return {
            "objective": float(objective),
            "is_valid": True,
        }
    except Exception:
        return _invalid()
