"""Score the compiled-Rust example from its candidate_runner execution record."""
from __future__ import annotations

import decimal
import re

# The scorer supplies a loader that excludes the candidate workspace.
if loader := globals().get("_load_candidate_path_normalizer"):
    normalize_candidate_path = loader()
else:
    from libreevolve.core.candidate import normalize_candidate_path

_BUILD_COMMAND = [
    "{toolchain}", "--edition=2021", "-D", "warnings", "src/main.rs", "-o", "program",
]
_RUNNER_COMMAND = ["{workspace}/program"]
_LOCK = "toolchain.lock"
_LOCK_SHA256 = "beaf2fbc6e95bea8f6143ad945f974e06c23af9b80502fb950bfb5a305d8f9d1"  # pragma: allowlist secret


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
    locks = execution.get("dependency_locks")
    if not isinstance(locks, list):
        return False
    paths: set[str] = set()
    for entry in locks:
        if not isinstance(entry, dict):
            return False
        path = entry.get("path")
        expected = entry.get("expected_sha256")
        actual = entry.get("actual_sha256")
        if not isinstance(path, str):
            return False
        try:
            if normalize_candidate_path(path) != path:
                return False
        except ValueError:
            return False
        if (
            path in paths
            or entry.get("status") != "match"
            or not isinstance(expected, str)
            or re.fullmatch(r"[0-9a-f]{64}", expected) is None
            or (path == _LOCK and expected != _LOCK_SHA256)
            or actual != expected
        ):
            return False
        paths.add(path)
    return _LOCK in paths


def _has_executable(artifacts: object) -> bool:
    # The build declares one literal artifact path.
    if not isinstance(artifacts, list) or len(artifacts) != 1:
        return False
    artifact = artifacts[0]
    return (
        isinstance(artifact, dict)
        and artifact.get("path") == "program"
        and isinstance(artifact.get("sha256"), str)
        and re.fullmatch(r"[0-9a-f]{64}", artifact["sha256"]) is not None
        and type(artifact.get("bytes")) is int
        and artifact["bytes"] > 0
    )


def evaluate(code: str, workspace: str, stage: dict) -> dict[str, float | bool]:
    del code, workspace
    if not isinstance(stage, dict):
        return {"score": 0.0, "is_valid": False}
    execution = stage.get("candidate_runner")
    if not isinstance(execution, dict):
        return {"score": 0.0, "is_valid": False}
    build = execution.get("build")
    runner = execution.get("runner")
    toolchain = execution.get("toolchain")
    environment = execution.get("execution_environment")
    if not all(isinstance(item, dict) for item in (build, runner, toolchain, environment)):
        return {"score": 0.0, "is_valid": False}
    selected = toolchain.get("selected")
    if (
        execution.get("schema") != "libreevolve.candidate_runner_execution.v1"
        or build.get("schema") != "libreevolve.candidate_runner_process.v1"
        or runner.get("schema") != "libreevolve.candidate_runner_process.v1"
        or build.get("command_template") != _BUILD_COMMAND
        or runner.get("command_template") != _RUNNER_COMMAND
        or execution.get("status") != "completed"
        or "failure_reason" not in execution
        or execution["failure_reason"] is not None
        or "failure_detail" not in execution
        or execution["failure_detail"] is not None
        or not _has_executable(execution.get("artifacts"))
        or execution.get("language_runner") != "rust"
        or execution.get("build_system") != "rustc_compiler"
        or environment.get("type") != "host_subprocess_v1"
        or not isinstance(selected, dict)
        or selected.get("candidate") != "rustc"
        or toolchain.get("attempts") != []
        or any(not isinstance(selected.get(key), str) or not selected[key].strip()
               for key in ("executable_basename", "version_output_sha256", "executable_sha256"))
        or selected["executable_basename"].lower() not in (
            selected["candidate"].lower(), selected["candidate"].lower() + ".exe"
        )
        or any(re.fullmatch(r"[0-9a-f]{64}", selected[key]) is None
               for key in ("version_output_sha256", "executable_sha256"))
        or type(build.get("returncode")) is not int
        or build.get("returncode") != 0
        or build.get("timed_out") is not False
        or "spawn_error" not in build
        or build["spawn_error"] is not None
        or not _locks_match(execution)
        or type(runner.get("returncode")) is not int
        or runner.get("returncode") != 0
        or not isinstance(runner.get("stdout"), str)
        or runner.get("timed_out") is not False
        or "spawn_error" not in runner
        or runner["spawn_error"] is not None
        or runner.get("stdout_truncated") is not False
    ):
        return {"score": 0.0, "is_valid": False}
    score = _score(runner["stdout"])
    if score is None:
        return {"score": 0.0, "is_valid": False}
    return {"score": score, "is_valid": True}
