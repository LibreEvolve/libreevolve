"""Score the compiled-C example from its candidate_runner execution record."""
from __future__ import annotations

_LOCK = "toolchain.lock"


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
    try:
        value = int(str(runner.get("stdout", "")).strip())
    except ValueError:
        return {"score": 0.0, "is_valid": False}
    return {"score": 1.0 / (1.0 + abs(value - 42)), "is_valid": True}
