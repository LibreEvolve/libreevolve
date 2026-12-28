"""Score the expression-DSL example from its candidate_runner execution record."""
from __future__ import annotations

from collections.abc import Mapping
import decimal
import re

# Exact decimal arithmetic: a huge but finite value (``10**400``) must score a
# tiny positive value, not overflow a float. Only plain decimal numbers are
# accepted, so NaN and infinity text are rejected.
_CONTEXT = decimal.Context(prec=50, Emax=decimal.MAX_EMAX, Emin=decimal.MIN_EMIN)
_NUMBER = re.compile(r"[+-]?(?:[0-9]+\.?[0-9]*|\.[0-9]+)(?:[eE][+-]?[0-9]+)?")


def _score(raw: str) -> float | None:
    """Return 1 / (1 + |value - 42|) for a finite decimal number, else None."""
    text = raw.strip()
    if _NUMBER.fullmatch(text) is None:
        return None
    try:
        with decimal.localcontext(_CONTEXT) as context:
            context.traps[decimal.Underflow] = True
            value = context.create_decimal(text)
            if not value.is_finite():
                return None
            # Tiny finite scores may round to zero without invalidating the value.
            context.traps[decimal.Underflow] = False
            difference = context.subtract(value, decimal.Decimal(42))
            if not difference.is_finite():
                return None
            distance = context.add(context.abs(difference), 1)
            if not distance.is_finite():
                return None
            result = context.divide(1, distance)
            if not result.is_finite():
                return None
            return float(result)
    except decimal.DecimalException:
        return None


def evaluate(code: str, workspace: str, stage: dict) -> dict[str, float | bool]:
    del code, workspace
    execution = stage.get("candidate_runner")
    if not isinstance(execution, Mapping):
        return {"score": 0.0, "is_valid": False}
    runner = execution.get("runner")
    environment = execution.get("execution_environment")
    if (
        not isinstance(runner, Mapping)
        or not isinstance(environment, Mapping)
        or execution.get("status") != "completed"
        or execution.get("language_runner") != "expression"
        or execution.get("build_system") != "expression_copy"
        or environment.get("type") != "host_subprocess_v1"
        or type(runner.get("returncode")) is not int
        or runner.get("returncode") != 0
        or runner.get("timed_out") is not False
        or runner.get("stdout_truncated") is not False
        or not isinstance(runner.get("stdout"), str)
    ):
        return {"score": 0.0, "is_valid": False}
    score = _score(runner["stdout"])
    if score is None:
        return {"score": 0.0, "is_valid": False}
    return {"score": score, "is_valid": True}
