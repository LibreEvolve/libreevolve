"""Score the expression-DSL example from its candidate_runner execution record."""
from __future__ import annotations

import math


def evaluate(code: str, workspace: str, stage: dict) -> dict[str, float | bool]:
    del code, workspace
    execution = stage.get("candidate_runner") or {}
    runner = execution.get("runner") or {}
    environment = execution.get("execution_environment") or {}
    if (
        execution.get("status") != "completed"
        or execution.get("language_runner") != "expression"
        or execution.get("build_system") != "expression_copy"
        or environment.get("type") != "host_subprocess_v1"
        or runner.get("returncode") != 0
        or runner.get("timed_out") is not False
        or runner.get("stdout_truncated") is not False
    ):
        return {"score": 0.0, "is_valid": False}
    try:
        value = float(str(runner.get("stdout", "")).strip())
    except ValueError:
        return {"score": 0.0, "is_valid": False}
    if not math.isfinite(value):
        return {"score": 0.0, "is_valid": False}
    return {"score": 1.0 / (1.0 + abs(value - 42.0)), "is_valid": True}
