"""Score the compiled-C example from its candidate_runner execution record."""
from __future__ import annotations

import decimal
import re

_LOCK = "toolchain.lock"


# Exact decimal arithmetic: a huge but finite output (for example 310 nines)
# must score a tiny positive value, not overflow a float. The wide exponent
# range keeps even extreme values representable without huge integers.
_CONTEXT = decimal.Context(prec=50, Emax=decimal.MAX_EMAX, Emin=decimal.MIN_EMIN)
_INTEGER = re.compile(r"[+-]?[0-9]+")


def _score(raw: str) -> float | None:
    """Return 1 / (1 + |value - 42|) for a decimal integer, else None."""
    text = raw.strip()
    if _INTEGER.fullmatch(text) is None:
        return None
    value = _CONTEXT.create_decimal(text)
    distance = _CONTEXT.add(_CONTEXT.abs(_CONTEXT.subtract(value, decimal.Decimal(42))), 1)
    return float(_CONTEXT.divide(1, distance))


def _locks_match(execution: dict) -> bool:
    locks = execution.get("dependency_locks") or []
    paths = {entry.get("path") for entry in locks if isinstance(entry, dict)}
    return _LOCK in paths and all(
        isinstance(entry, dict) and entry.get("status") == "match" for entry in locks
    )


def evaluate(code: str, workspace: str, stage: dict) -> dict[str, float | bool]:
    del code, workspace
    execution = stage.get("candidate_runner") or {}
    runner = execution.get("runner") or {}
    toolchain = execution.get("toolchain") or {}
    environment = execution.get("execution_environment") or {}
    if (
        execution.get("status") != "completed"
        or execution.get("language_runner") != "c"
        or execution.get("build_system") != "c_compiler"
        or environment.get("type") != "host_subprocess_v1"
        or not isinstance(toolchain.get("selected"), dict)
        or not _locks_match(execution)
        or runner.get("returncode") != 0
        or runner.get("timed_out") is not False
        or runner.get("stdout_truncated") is not False
    ):
        return {"score": 0.0, "is_valid": False}
    score = _score(str(runner.get("stdout", "")))
    if score is None:
        return {"score": 0.0, "is_valid": False}
    return {"score": score, "is_valid": True}
