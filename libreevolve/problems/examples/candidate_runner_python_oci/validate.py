"""Score the OCI-isolated Python example from its candidate_runner execution record.

The record must show the digest-pinned image, ``--network=none`` and
``--pull=never``; anything else (including any host execution) scores invalid.
"""
from __future__ import annotations

_IMAGE = (
    "docker.io/library/python@sha256:"
    "6d43704baacd1bfbe7c295d7f13079d5d8104ed33568873133f8fc69980419df"  # pragma: allowlist secret
)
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
        or execution.get("language_runner") != "python_oci"
        or execution.get("build_system") != "python_bytecode_oci"
        or environment.get("type") != "oci_container_v1"
        or environment.get("image") != _IMAGE
        or environment.get("network") != "none"
        or environment.get("pull_policy") != "never"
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
