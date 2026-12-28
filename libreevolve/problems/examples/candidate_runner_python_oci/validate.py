"""Score the OCI-isolated Python example from its candidate_runner execution record.

The record must show the digest-pinned image, ``--network=none`` and
``--pull=never``; anything else (including any host execution) scores invalid.
"""
from __future__ import annotations

import decimal
import re

# The scorer supplies a loader that excludes the candidate workspace.
if loader := globals().get("_load_candidate_path_normalizer"):
    normalize_candidate_path = loader()
else:
    from libreevolve.core.candidate import normalize_candidate_path

_IMAGE = (
    "docker.io/library/python@sha256:"
    "6d43704baacd1bfbe7c295d7f13079d5d8104ed33568873133f8fc69980419df"  # pragma: allowlist secret
)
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
            or actual != expected
        ):
            return False
        paths.add(path)
    return _LOCK in paths


def evaluate(code: str, workspace: str, stage: dict) -> dict[str, float | bool]:
    del code, workspace
    if not isinstance(stage, dict):
        return {"score": 0.0, "is_valid": False}
    execution = stage.get("candidate_runner")
    if not isinstance(execution, dict):
        return {"score": 0.0, "is_valid": False}
    runner = execution.get("runner")
    toolchain = execution.get("toolchain")
    environment = execution.get("execution_environment")
    if not all(isinstance(item, dict) for item in (runner, toolchain, environment)):
        return {"score": 0.0, "is_valid": False}
    if (
        execution.get("status") != "completed"
        or execution.get("language_runner") != "python_oci"
        or execution.get("build_system") != "python_bytecode_oci"
        or environment.get("type") != "oci_container_v1"
        or environment.get("image") != _IMAGE
        or environment.get("network") != "none"
        or environment.get("pull_policy") != "never"
        or not isinstance(toolchain.get("selected"), dict)
        or not _locks_match(execution)
        or type(runner.get("returncode")) is not int
        or runner.get("returncode") != 0
        or not isinstance(runner.get("stdout"), str)
        or runner.get("timed_out") is not False
        or runner.get("stdout_truncated") is not False
    ):
        return {"score": 0.0, "is_valid": False}
    score = _score(runner["stdout"])
    if score is None:
        return {"score": 0.0, "is_valid": False}
    return {"score": score, "is_valid": True}
