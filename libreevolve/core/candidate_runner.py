"""Multi-language candidate builds and runs for ``mode: candidate_runner`` stages.

A ``candidate_runner`` eval stage builds the candidate workspace with a declared
build system, runs it with a declared language runner, and then hands the
execution record to the problem-owned validator, whose ``evaluate(code,
workspace, stage)`` reads ``stage["candidate_runner"]``.  This module owns:

* strict normalization of ``candidate_language_runners`` and
  ``candidate_build_systems`` declarations (plain JSON-safe dicts),
* validation of the stage bindings that reference them, and
* the build/run execution itself, on one of two execution environments:

  ``host_subprocess_v1``
      Local subprocesses in a materialized temporary workspace.  This is
      **not** a security sandbox.  Timeouts kill the owned process tree via
      the injected process runner (the evaluator passes its own validator
      launcher, which uses a new session/process group and a Windows kill job).
  ``host_restricted_v1``
      Local subprocesses launched through
      :mod:`libreevolve.core.restricted_worker`: an unprivileged network
      namespace where the kernel allows one, POSIX rlimits or a Windows Job
      Object, a scrubbed environment and a private temporary directory.  Each
      process record carries a ``libreevolve.restricted_worker_isolation.v1``
      record naming the layers actually active.  Still **not** a security
      sandbox (no seccomp, no filesystem namespace).
  ``oci_container_v1``
      Digest-pinned rootless Podman/Docker through
      :class:`libreevolve.core.sandbox_oci.OciCandidateRunner`, with
      ``--network=none``, a read-only root filesystem and ``--pull=never``.  A
      missing or non-rootless runtime fails closed; there is never a host
      fallback.

Records keep declared command templates, basenames and hashes, never absolute
host paths.  A matching toolchain or lock hash is evidence about one host at one
time, not a reproducibility guarantee.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
import fnmatch
import hashlib
import os
from pathlib import Path, PurePosixPath
import re
import shutil
import signal
import subprocess
import sys
import time
import unicodedata

from libreevolve.core.candidate import CandidateWorkspace, normalize_candidate_path
from libreevolve.core.candidate_toolchain import toolchain_version_output_sha256
from libreevolve.core.path_utils import is_path_link
from libreevolve.core.redaction import redact_sensitive_text
from libreevolve.core.restricted_worker import (
    NETWORK_DENY,
    RESTRICTED_WORKER_FAILURE_REASONS,
    RestrictedWorkerLimits,
    RestrictedWorkerPolicy,
    launch_restricted,
)
from libreevolve.core.sandbox_oci import (
    CONTAINER_WORKSPACE_PATH,
    SUPPORTED_OCI_RUNTIMES,
    OciCandidateRunner,
    OciImageReferenceError,
    OciRunResult,
    OciSandboxConfig,
    OciSandboxError,
    OciRuntimeUnavailableError,
    validate_image_reference,
)

CANDIDATE_RUNNER_EXECUTION_SCHEMA = "libreevolve.candidate_runner_execution.v1"
CANDIDATE_RUNNER_PROCESS_SCHEMA = "libreevolve.candidate_runner_process.v1"
CANDIDATE_RUNNER_EXECUTION_STATUS = "executable_local_subprocess"
DECLARATION_EXECUTION_STATUSES = frozenset(
    {"declared_metadata_only", "unsupported", CANDIDATE_RUNNER_EXECUTION_STATUS}
)
HOST_EXECUTION_ENVIRONMENT = "host_subprocess_v1"
OCI_EXECUTION_ENVIRONMENT = "oci_container_v1"
HOST_RESTRICTED_EXECUTION_ENVIRONMENT = "host_restricted_v1"
EXECUTION_ENVIRONMENTS = (
    HOST_EXECUTION_ENVIRONMENT,
    OCI_EXECUTION_ENVIRONMENT,
    HOST_RESTRICTED_EXECUTION_ENVIRONMENT,
)
MAX_RESTRICTED_CPU_SECONDS = 86_400
MAX_RESTRICTED_MEMORY_MB = 65_536
MAX_RESTRICTED_OPEN_FILES = 65_536
MAX_RESTRICTED_PROCESSES = 4096
MAX_RESTRICTED_FILE_MB = 65_536
MAX_RESTRICTED_OUTPUT_MB = 1024
COMMAND_PLACEHOLDERS = frozenset({"{python}", "{workspace}", "{primary}", "{toolchain}"})

MAX_COMMAND_TOKENS = 64
MAX_TOOLCHAIN_CANDIDATES = 16
MAX_DEPENDENCY_LOCKS = 64
MAX_RECORDED_ARTIFACTS = 64
MAX_CONTAINER_TMPFS_MB = 4096
MAX_CONTAINER_MEMORY_MB = 65536
MAX_CONTAINER_CPUS = 64.0
MAX_CONTAINER_PIDS = 4096
DEFAULT_OUTPUT_MAX_CHARS = 20_000
_TOOLCHAIN_PROBE_TIMEOUT_SEC = 10.0
_HASH_CHUNK_BYTES = 1024 * 1024
_KILL_WAIT_SEC = 5.0

_IDENTIFIER_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}")
_PLACEHOLDER_RE = re.compile(r"\{[A-Za-z_][A-Za-z0-9_]*\}")

# Typed failure reasons recorded as ``failure_reason`` and used as the stage
# error.  Each one means the scorer was never started.
FAILURE_REASONS = frozenset(
    {
        "candidate_runner_workspace_mismatch",
        "candidate_runner_lock_mismatch",
        "candidate_runner_toolchain_unavailable",
        "candidate_runner_toolchain_mismatch",
        "candidate_runner_oci_runtime_unavailable",
        "candidate_runner_oci_launch_refused",
        "candidate_runner_build_failed",
        "candidate_build_timeout",
        "candidate_runner_build_artifact_missing",
        "candidate_runner_run_failed",
        "candidate_runner_timeout",
        "candidate_runner_spawn_error",
        "candidate_runner_command_blocked",
    }
    | RESTRICTED_WORKER_FAILURE_REASONS
)


class CandidateRunnerConfigError(ValueError):
    """Raised when runner/build declarations or stage bindings are invalid."""


# ---------------------------------------------------------------------------
# Declaration normalization
# ---------------------------------------------------------------------------


def _text(path: str, value: object, *, allow_empty: bool = False) -> str:
    if not isinstance(value, str):
        raise CandidateRunnerConfigError(f"{path} must be a string")
    if not allow_empty and not value.strip():
        raise CandidateRunnerConfigError(f"{path} must be a non-empty string")
    if redact_sensitive_text(value) != value:
        raise CandidateRunnerConfigError(f"{path} must not contain secret-like text")
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in value):
        raise CandidateRunnerConfigError(f"{path} must be manifest-safe text")
    if any(unicodedata.category(ch) == "Cf" for ch in value):
        raise CandidateRunnerConfigError(f"{path} must be display-safe text")
    return value


def _identifier(path: str, value: object) -> str:
    text = _text(path, value)
    if _IDENTIFIER_RE.fullmatch(text) is None:
        raise CandidateRunnerConfigError(f"{path} must be a manifest-safe identifier")
    return text.lower()


def _sha256(path: str, value: object) -> str:
    if not isinstance(value, str) or re.fullmatch(r"[0-9a-f]{64}", value) is None:
        raise CandidateRunnerConfigError(f"{path} must be a lowercase sha256 hex digest")
    return value


def _optional_sha256(path: str, value: object) -> str | None:
    return None if value is None else _sha256(path, value)


def _bool(path: str, value: object) -> bool:
    if not isinstance(value, bool):
        raise CandidateRunnerConfigError(f"{path} must be a boolean")
    return value


def _int(path: str, value: object, *, minimum: int, maximum: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or not minimum <= value <= maximum:
        raise CandidateRunnerConfigError(
            f"{path} must be an integer between {minimum} and {maximum}"
        )
    return value


def _reject_unknown(path: str, value: Mapping, allowed: set[str]) -> None:
    non_string = [key for key in value if not isinstance(key, str)]
    if non_string:
        raise CandidateRunnerConfigError(f"{path} keys must be strings")
    unknown = sorted(key for key in value if key not in allowed)
    if unknown:
        raise CandidateRunnerConfigError(f"{path} has unknown key(s): {unknown}")


def _glob_patterns(path: str, value: object) -> list[str]:
    if value is None:
        return []
    if not isinstance(value, list):
        raise CandidateRunnerConfigError(f"{path} must be a list of glob patterns")
    patterns: list[str] = []
    for index, item in enumerate(value):
        pattern = _text(f"{path}[{index}]", item)
        if pattern != pattern.strip() or "\\" in pattern:
            raise CandidateRunnerConfigError(f"{path}[{index}] must be a path-safe glob")
        pure = PurePosixPath(pattern)
        if pure.is_absolute() or ".." in pure.parts or re.match(r"^[A-Za-z]:", pattern):
            raise CandidateRunnerConfigError(
                f"{path}[{index}] must be a relative workspace glob"
            )
        patterns.append(pattern)
    return patterns


def _command(path: str, value: object, *, required: bool = False) -> list[str]:
    if value in (None, "", []):
        if required:
            raise CandidateRunnerConfigError(f"{path} is required")
        return []
    if not isinstance(value, list):
        raise CandidateRunnerConfigError(f"{path} must be a list of command tokens")
    if len(value) > MAX_COMMAND_TOKENS:
        raise CandidateRunnerConfigError(f"{path} must have at most {MAX_COMMAND_TOKENS} tokens")
    command: list[str] = []
    for index, token in enumerate(value):
        text = _text(f"{path}[{index}]", token)
        for placeholder in _PLACEHOLDER_RE.findall(text):
            if placeholder not in COMMAND_PLACEHOLDERS:
                raise CandidateRunnerConfigError(
                    f"{path}[{index}] uses unknown placeholder {placeholder!r}; "
                    f"allowed: {sorted(COMMAND_PLACEHOLDERS)}"
                )
        command.append(text)
    return command


def _executable_candidates(path: str, value: object) -> list[str]:
    if value is None:
        return []
    if not isinstance(value, list):
        raise CandidateRunnerConfigError(f"{path} must be a list of executable names")
    if len(value) > MAX_TOOLCHAIN_CANDIDATES:
        raise CandidateRunnerConfigError(
            f"{path} must have at most {MAX_TOOLCHAIN_CANDIDATES} entries"
        )
    seen: set[str] = set()
    candidates: list[str] = []
    for index, item in enumerate(value):
        candidate = _text(f"{path}[{index}]", item)
        if _PLACEHOLDER_RE.search(candidate):
            raise CandidateRunnerConfigError(f"{path}[{index}] must name an executable")
        key = candidate.casefold()
        if key in seen:
            raise CandidateRunnerConfigError(f"{path} must not contain duplicates")
        seen.add(key)
        candidates.append(candidate)
    return candidates


def _dependency_locks(path: str, value: object) -> dict[str, str]:
    if value is None:
        return {}
    if not isinstance(value, dict):
        raise CandidateRunnerConfigError(f"{path} must map workspace paths to sha256 digests")
    if len(value) > MAX_DEPENDENCY_LOCKS:
        raise CandidateRunnerConfigError(f"{path} must have at most {MAX_DEPENDENCY_LOCKS} entries")
    normalized: dict[str, str] = {}
    for raw_path, digest in value.items():
        if not isinstance(raw_path, str):
            raise CandidateRunnerConfigError(f"{path} keys must be strings")
        try:
            candidate_path = normalize_candidate_path(raw_path)
        except ValueError as exc:
            raise CandidateRunnerConfigError(f"{path} contains an unsafe path") from exc
        if candidate_path in normalized:
            raise CandidateRunnerConfigError(f"{path} contains duplicate normalized paths")
        normalized[candidate_path] = _sha256(f"{path}.{candidate_path}", digest)
    return {key: normalized[key] for key in sorted(normalized)}


def _runtime_basename(candidate: str) -> str:
    name = PurePosixPath(candidate.replace("\\", "/")).name.casefold()
    return name[:-4] if name.endswith(".exe") else name


def normalize_execution_environment(path: str, value: object) -> dict:
    """Normalize one build system's ``execution_environment`` declaration."""
    if value in (None, {}):
        return {"type": HOST_EXECUTION_ENVIRONMENT}
    if not isinstance(value, dict):
        raise CandidateRunnerConfigError(f"{path} must be a mapping")
    _reject_unknown(path, value, {
        "type", "runtime_candidates", "image", "pull_policy", "network",
        "read_only_rootfs", "tmpfs_mb", "tmpfs_exec", "memory_mb", "cpus",
        "pids_limit", "require_rootless", "require_network_isolation",
        "cpu_seconds", "max_open_files", "max_processes", "max_file_mb",
        "max_output_mb",
    })
    environment_type = value.get("type", HOST_EXECUTION_ENVIRONMENT)
    if environment_type not in EXECUTION_ENVIRONMENTS:
        raise CandidateRunnerConfigError(
            f"{path}.type must be one of {list(EXECUTION_ENVIRONMENTS)}"
        )
    if environment_type == HOST_EXECUTION_ENVIRONMENT:
        if set(value) - {"type"}:
            raise CandidateRunnerConfigError(
                f"{path}: {HOST_EXECUTION_ENVIRONMENT} only accepts the type field"
            )
        return {"type": HOST_EXECUTION_ENVIRONMENT}
    if environment_type == HOST_RESTRICTED_EXECUTION_ENVIRONMENT:
        return _normalize_restricted_environment(path, value)
    restricted_only = {
        "require_network_isolation", "cpu_seconds", "max_open_files",
        "max_processes", "max_file_mb", "max_output_mb",
    } & set(value)
    if restricted_only:
        raise CandidateRunnerConfigError(
            f"{path}: {sorted(restricted_only)} only apply to "
            f"{HOST_RESTRICTED_EXECUTION_ENVIRONMENT}"
        )
    runtime_candidates = _executable_candidates(
        f"{path}.runtime_candidates",
        value.get("runtime_candidates", list(SUPPORTED_OCI_RUNTIMES)),
    )
    if not runtime_candidates:
        raise CandidateRunnerConfigError(f"{path}.runtime_candidates must not be empty")
    runtimes: list[str] = []
    for index, candidate in enumerate(runtime_candidates):
        basename = _runtime_basename(candidate)
        if basename not in SUPPORTED_OCI_RUNTIMES or basename != candidate.casefold():
            raise CandidateRunnerConfigError(
                f"{path}.runtime_candidates[{index}] must be 'podman' or 'docker'"
            )
        runtimes.append(basename)
    image = _text(f"{path}.image", value.get("image"))
    try:
        validate_image_reference(image, strict_image_digest=True)
    except OciImageReferenceError as exc:
        raise CandidateRunnerConfigError(
            f"{path}.image must be an immutable OCI image reference pinned with "
            f"@sha256:<64 lowercase hex>: {exc}"
        ) from exc
    # The OCI runner always passes --pull=never and --network=none; only the
    # values it actually enforces are accepted, so a config cannot ask for a
    # network pull or networking that would silently not happen.
    if value.get("pull_policy", "never") != "never":
        raise CandidateRunnerConfigError(
            f"{path}.pull_policy must be 'never'; pre-pull the digest-pinned image"
        )
    if value.get("network", "none") != "none":
        raise CandidateRunnerConfigError(f"{path}.network must be 'none'")
    if value.get("read_only_rootfs", True) is not True:
        raise CandidateRunnerConfigError(f"{path}.read_only_rootfs must be true")
    if value.get("require_rootless", True) is not True:
        raise CandidateRunnerConfigError(f"{path}.require_rootless must be true")
    cpus = value.get("cpus", 1.0)
    if (
        isinstance(cpus, bool)
        or not isinstance(cpus, (int, float))
        or not 0 < float(cpus) <= MAX_CONTAINER_CPUS
    ):
        raise CandidateRunnerConfigError(
            f"{path}.cpus must be > 0 and <= {MAX_CONTAINER_CPUS:g}"
        )
    return {
        "type": OCI_EXECUTION_ENVIRONMENT,
        "runtime_candidates": runtimes,
        "image": image,
        "pull_policy": "never",
        "network": "none",
        "read_only_rootfs": True,
        "require_rootless": True,
        "tmpfs_mb": _int(f"{path}.tmpfs_mb", value.get("tmpfs_mb", 64),
                         minimum=1, maximum=MAX_CONTAINER_TMPFS_MB),
        "tmpfs_exec": _bool(f"{path}.tmpfs_exec", value.get("tmpfs_exec", False)),
        "memory_mb": _int(f"{path}.memory_mb", value.get("memory_mb", 512),
                          minimum=64, maximum=MAX_CONTAINER_MEMORY_MB),
        "cpus": float(cpus),
        "pids_limit": _int(f"{path}.pids_limit", value.get("pids_limit", 128),
                           minimum=16, maximum=MAX_CONTAINER_PIDS),
    }


def _normalize_restricted_environment(path: str, value: Mapping) -> dict:
    allowed = {
        "type", "network", "require_network_isolation", "cpu_seconds",
        "memory_mb", "max_open_files", "max_processes", "max_file_mb",
        "max_output_mb",
    }
    extra = set(value) - allowed
    if extra:
        raise CandidateRunnerConfigError(
            f"{path}: {HOST_RESTRICTED_EXECUTION_ENVIRONMENT} does not accept {sorted(extra)}"
        )
    if value.get("network", "none") != "none":
        raise CandidateRunnerConfigError(f"{path}.network must be 'none'")
    max_processes = value.get("max_processes")
    return {
        "type": HOST_RESTRICTED_EXECUTION_ENVIRONMENT,
        "network": "none",
        "require_network_isolation": _bool(
            f"{path}.require_network_isolation", value.get("require_network_isolation", False)
        ),
        "cpu_seconds": _int(f"{path}.cpu_seconds", value.get("cpu_seconds", 60),
                            minimum=1, maximum=MAX_RESTRICTED_CPU_SECONDS),
        "memory_mb": _int(f"{path}.memory_mb", value.get("memory_mb", 2048),
                          minimum=64, maximum=MAX_RESTRICTED_MEMORY_MB),
        "max_open_files": _int(f"{path}.max_open_files", value.get("max_open_files", 256),
                               minimum=16, maximum=MAX_RESTRICTED_OPEN_FILES),
        "max_processes": None if max_processes is None else _int(
            f"{path}.max_processes", max_processes, minimum=1, maximum=MAX_RESTRICTED_PROCESSES
        ),
        "max_file_mb": _int(f"{path}.max_file_mb", value.get("max_file_mb", 256),
                            minimum=1, maximum=MAX_RESTRICTED_FILE_MB),
        "max_output_mb": _int(f"{path}.max_output_mb", value.get("max_output_mb", 8),
                              minimum=1, maximum=MAX_RESTRICTED_OUTPUT_MB),
    }


def _execution_status(path: str, value: object) -> str:
    if value not in DECLARATION_EXECUTION_STATUSES:
        raise CandidateRunnerConfigError(
            f"{path} must be one of {sorted(DECLARATION_EXECUTION_STATUSES)}"
        )
    assert isinstance(value, str)
    return value


def normalize_language_runners(value: object) -> list[dict]:
    """Normalize ``candidate_language_runners`` into JSON-safe dicts."""
    if value is None:
        return []
    if not isinstance(value, list):
        raise CandidateRunnerConfigError("candidate_language_runners must be a list")
    normalized: list[dict] = []
    seen: set[str] = set()
    for index, item in enumerate(value):
        path = f"candidate_language_runners[{index}]"
        if not isinstance(item, dict):
            raise CandidateRunnerConfigError(f"{path} must be a mapping")
        _reject_unknown(path, item, {
            "language", "candidate_role", "file_patterns", "marker_grammar",
            "runner_command", "execution_status", "notes",
        })
        if "language" not in item:
            raise CandidateRunnerConfigError(f"{path}.language is required")
        language = _identifier(f"{path}.language", item["language"])
        if language in seen:
            raise CandidateRunnerConfigError(
                f"duplicate candidate language runner declaration {language!r}"
            )
        seen.add(language)
        status = _execution_status(
            f"{path}.execution_status",
            item.get("execution_status", "declared_metadata_only"),
        )
        runner_command = _command(
            f"{path}.runner_command",
            item.get("runner_command"),
            required=status == CANDIDATE_RUNNER_EXECUTION_STATUS,
        )
        if runner_command and runner_command[0] == "{toolchain}":
            raise CandidateRunnerConfigError(
                f"{path}.runner_command must not start with '{{toolchain}}'; "
                "the toolchain belongs to the build system"
            )
        normalized.append({
            "language": language,
            "candidate_role": _text(
                f"{path}.candidate_role",
                item.get("candidate_role", "task_primary_text"),
            ),
            "file_patterns": _glob_patterns(f"{path}.file_patterns", item.get("file_patterns")),
            "marker_grammar": _text(
                f"{path}.marker_grammar",
                item.get("marker_grammar", "whole_file_text_v1"),
            ),
            "runner_command": runner_command,
            "execution_status": status,
            "notes": _text(f"{path}.notes", item.get("notes", ""), allow_empty=True),
        })
    return normalized


def normalize_build_systems(value: object) -> list[dict]:
    """Normalize ``candidate_build_systems`` into JSON-safe dicts."""
    if value is None:
        return []
    if not isinstance(value, list):
        raise CandidateRunnerConfigError("candidate_build_systems must be a list")
    normalized: list[dict] = []
    seen: set[str] = set()
    for index, item in enumerate(value):
        path = f"candidate_build_systems[{index}]"
        if not isinstance(item, dict):
            raise CandidateRunnerConfigError(f"{path} must be a mapping")
        _reject_unknown(path, item, {
            "name", "build_files", "build_command", "artifact_patterns",
            "execution_environment", "toolchain_candidates",
            "toolchain_version_command", "toolchain_executable_sha256",
            "toolchain_version_output_sha256", "dependency_lock_sha256",
            "execution_status", "notes",
        })
        if "name" not in item:
            raise CandidateRunnerConfigError(f"{path}.name is required")
        name = _identifier(f"{path}.name", item["name"])
        if name in seen:
            raise CandidateRunnerConfigError(
                f"duplicate candidate build system declaration {name!r}"
            )
        seen.add(name)
        status = _execution_status(
            f"{path}.execution_status",
            item.get("execution_status", "declared_metadata_only"),
        )
        build_command = _command(
            f"{path}.build_command",
            item.get("build_command"),
            required=status == CANDIDATE_RUNNER_EXECUTION_STATUS,
        )
        candidates = _executable_candidates(
            f"{path}.toolchain_candidates", item.get("toolchain_candidates")
        )
        version_command = _command(
            f"{path}.toolchain_version_command", item.get("toolchain_version_command")
        )
        if candidates and not version_command:
            version_command = ["{toolchain}", "--version"]
        executable_sha256 = _optional_sha256(
            f"{path}.toolchain_executable_sha256", item.get("toolchain_executable_sha256")
        )
        version_output_sha256 = _optional_sha256(
            f"{path}.toolchain_version_output_sha256",
            item.get("toolchain_version_output_sha256"),
        )
        environment = normalize_execution_environment(
            f"{path}.execution_environment", item.get("execution_environment")
        )
        uses_toolchain = any("{toolchain}" in token for token in build_command)
        if candidates:
            if version_command[0] != "{toolchain}":
                raise CandidateRunnerConfigError(
                    f"{path}.toolchain_version_command must begin with '{{toolchain}}'"
                )
            if environment["type"] == OCI_EXECUTION_ENVIRONMENT and executable_sha256:
                raise CandidateRunnerConfigError(
                    f"{path}.toolchain_executable_sha256 is unsupported for "
                    f"{OCI_EXECUTION_ENVIRONMENT}; the image digest pins the toolchain"
                )
        else:
            if uses_toolchain:
                raise CandidateRunnerConfigError(
                    f"{path}.build_command uses '{{toolchain}}' but no "
                    "toolchain_candidates are configured"
                )
            if version_command or executable_sha256 or version_output_sha256:
                raise CandidateRunnerConfigError(
                    f"{path} toolchain commands and pins require toolchain_candidates"
                )
        if environment["type"] == OCI_EXECUTION_ENVIRONMENT and any(
            "{python}" in token for token in build_command
        ):
            raise CandidateRunnerConfigError(
                f"{path}.build_command must not use '{{python}}' (the host "
                f"interpreter) inside {OCI_EXECUTION_ENVIRONMENT}"
            )
        normalized.append({
            "name": name,
            "build_files": _glob_patterns(f"{path}.build_files", item.get("build_files")),
            "build_command": build_command,
            "artifact_patterns": _glob_patterns(
                f"{path}.artifact_patterns", item.get("artifact_patterns")
            ),
            "execution_environment": environment,
            "toolchain_candidates": candidates,
            "toolchain_version_command": version_command,
            "toolchain_executable_sha256": executable_sha256,
            "toolchain_version_output_sha256": version_output_sha256,
            "dependency_lock_sha256": _dependency_locks(
                f"{path}.dependency_lock_sha256", item.get("dependency_lock_sha256")
            ),
            "execution_status": status,
            "notes": _text(f"{path}.notes", item.get("notes", ""), allow_empty=True),
        })
    return normalized


def validate_stage_bindings(
    stages: object,
    language_runners: Sequence[Mapping],
    build_systems: Sequence[Mapping],
    *,
    validator_network_policy: str,
) -> None:
    """Check every ``candidate_runner`` stage references executable declarations.

    Lower-cases the stage's ``language_runner``/``build_system`` in place so
    they match the normalized declaration ids.
    """
    if not isinstance(stages, list):
        return
    languages = {str(item.get("language")): item for item in language_runners}
    builds = {str(item.get("name")): item for item in build_systems}
    for index, stage in enumerate(stages):
        if not isinstance(stage, dict) or stage.get("mode") != "candidate_runner":
            continue
        label = f"eval_stages[{index}]"
        language_id = stage.get("language_runner")
        if not isinstance(language_id, str) or not language_id:
            raise CandidateRunnerConfigError(
                f"{label}.language_runner is required for candidate_runner stages"
            )
        language = languages.get(language_id.lower())
        if language is None:
            raise CandidateRunnerConfigError(
                f"{label}.language_runner references unknown candidate language "
                f"runner {language_id!r}"
            )
        if language.get("execution_status") != CANDIDATE_RUNNER_EXECUTION_STATUS:
            raise CandidateRunnerConfigError(
                f"{label}.language_runner must reference an "
                f"{CANDIDATE_RUNNER_EXECUTION_STATUS!r} declaration"
            )
        stage["language_runner"] = language_id.lower()
        environment = HOST_EXECUTION_ENVIRONMENT
        build_id = stage.get("build_system")
        if build_id is not None:
            if not isinstance(build_id, str) or not build_id:
                raise CandidateRunnerConfigError(
                    f"{label}.build_system must be a non-empty identifier"
                )
            build = builds.get(build_id.lower())
            if build is None:
                raise CandidateRunnerConfigError(
                    f"{label}.build_system references unknown candidate build "
                    f"system {build_id!r}"
                )
            if build.get("execution_status") != CANDIDATE_RUNNER_EXECUTION_STATUS:
                raise CandidateRunnerConfigError(
                    f"{label}.build_system must reference an "
                    f"{CANDIDATE_RUNNER_EXECUTION_STATUS!r} declaration"
                )
            stage["build_system"] = build_id.lower()
            environment = build["execution_environment"]["type"]
        if environment == OCI_EXECUTION_ENVIRONMENT and any(
            "{python}" in token for token in language["runner_command"]
        ):
            raise CandidateRunnerConfigError(
                f"{label}: runner_command must not use '{{python}}' (the host "
                f"interpreter) inside {OCI_EXECUTION_ENVIRONMENT}"
            )
        if validator_network_policy != "host":
            raise CandidateRunnerConfigError(
                f"{label}.mode='candidate_runner' requires "
                "validator_network_policy='host': denying network to arbitrary "
                "host child processes needs an OS sandbox this runner does not provide"
            )


# ---------------------------------------------------------------------------
# Execution
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class ProcessOutcome:
    """Result of one owned host or container process."""

    returncode: int | None
    stdout: str
    stderr: str
    timed_out: bool = False
    elapsed_sec: float = 0.0
    cleanup: dict = field(default_factory=dict)
    spawn_error: str | None = None
    # Set only by ``host_restricted_v1``: the isolation record and a typed
    # restricted-worker failure reason when a limit or isolation check failed.
    isolation: dict | None = None
    limit_reason: str | None = None


HostProcessRunner = Callable[[list[str], Path, float, dict[str, str]], ProcessOutcome]
OciRunnerFactory = Callable[[OciSandboxConfig], OciCandidateRunner]


def run_owned_host_process(
    argv: list[str],
    cwd: Path,
    timeout_sec: float,
    env: dict[str, str],
) -> ProcessOutcome:
    """Run ``argv`` in its own session/process group; kill the tree on timeout.

    Portable default used when no evaluator launcher is injected.  On POSIX the
    whole session is killed with ``SIGKILL``; on Windows the child gets a new
    process group and is killed directly (descendants that escaped the group
    are not tracked here; the evaluator's launcher adds a kill-on-close job).
    """
    kwargs: dict[str, object] = {
        "cwd": str(cwd),
        "env": env,
        "stdin": subprocess.DEVNULL,
        "stdout": subprocess.PIPE,
        "stderr": subprocess.PIPE,
    }
    if os.name == "nt":
        kwargs["creationflags"] = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
    else:
        kwargs["start_new_session"] = True
    started = time.perf_counter()
    try:
        proc = subprocess.Popen(argv, **kwargs)  # noqa: S603 - argv list, no shell
    except OSError as exc:
        return ProcessOutcome(None, "", "", spawn_error=f"{type(exc).__name__}: {exc.strerror or exc}")
    try:
        stdout, stderr = proc.communicate(timeout=timeout_sec)
    except subprocess.TimeoutExpired:
        cleanup = _kill_owned_tree(proc)
        try:
            stdout, stderr = proc.communicate(timeout=_KILL_WAIT_SEC)
        except subprocess.TimeoutExpired:
            stdout, stderr = b"", b""
            cleanup["reaped"] = False
        return ProcessOutcome(
            None,
            _decode(stdout),
            _decode(stderr),
            timed_out=True,
            elapsed_sec=time.perf_counter() - started,
            cleanup=cleanup,
        )
    except BaseException:
        _kill_owned_tree(proc)
        proc.wait(timeout=_KILL_WAIT_SEC)
        raise
    return ProcessOutcome(
        proc.returncode,
        _decode(stdout),
        _decode(stderr),
        elapsed_sec=time.perf_counter() - started,
    )


def _kill_owned_tree(proc: subprocess.Popen) -> dict:
    cleanup: dict[str, object] = {"action": "kill_process_tree", "pid_scope": "owned"}
    try:
        if os.name != "nt":
            os.killpg(proc.pid, signal.SIGKILL)
            cleanup["method"] = "killpg"
        else:
            proc.kill()
            cleanup["method"] = "kill"
        cleanup["ok"] = True
    except ProcessLookupError:
        cleanup["ok"] = True
        cleanup["method"] = "already_exited"
    except OSError as exc:
        cleanup["ok"] = False
        cleanup["error"] = type(exc).__name__
        try:
            proc.kill()
        except OSError:
            pass
    return cleanup


def _decode(value: object) -> str:
    if value is None:
        return ""
    if isinstance(value, bytes):
        return value.decode("utf-8", errors="replace")
    return str(value)


def _bounded(text: str, limit: int) -> tuple[str, bool]:
    if len(text) <= limit:
        return text, False
    return text[:limit], True


def _file_sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(_HASH_CHUNK_BYTES), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _relative_files(root: Path) -> list[str]:
    files: list[str] = []
    for current, dirnames, filenames in os.walk(root):
        current_path = Path(current)
        dirnames[:] = sorted(d for d in dirnames if not is_path_link(current_path / d))
        for name in sorted(filenames):
            path = current_path / name
            if is_path_link(path) or not path.is_file():
                continue
            files.append(path.relative_to(root).as_posix())
    return files


def _matches(relative: str, pattern: str) -> bool:
    if fnmatch.fnmatchcase(relative, pattern):
        return True
    # ``dir/**`` also matches files directly under ``dir``.
    if pattern.endswith("/**"):
        return relative.startswith(pattern[:-2])
    return False


def authorize_host_command(
    argv: Sequence[str],
    policy: Mapping[str, object] | None,
    *,
    env: Mapping[str, str],
    which: Callable[..., str | None] = shutil.which,
) -> str | None:
    """Return a block reason if ``policy`` forbids launching ``argv`` on the host.

    Mirrors the decision order of the validator-side
    :class:`~libreevolve.core.external_command_policy.ExternalCommandPolicyRuntime`
    for a direct (non-shell) launch: ``mode: deny`` blocks everything, then the
    basename ``command_allowlist`` and the resolved-path ``path_allowlist``.
    """
    if not policy:
        return None
    if policy.get("mode") == "deny":
        return "policy_denied"
    executable = str(argv[0]) if argv else ""
    command_rules = list(policy.get("command_allowlist") or [])
    path_rules = list(policy.get("path_allowlist") or [])
    basename = PurePosixPath(executable.replace("\\", "/")).name
    if command_rules and not any(
        fnmatch.fnmatchcase(os.path.normcase(basename), os.path.normcase(str(rule)))
        for rule in command_rules
    ):
        return "command_not_allowlisted"
    if path_rules:
        if os.path.isabs(executable):
            resolved = os.path.realpath(executable)
        else:
            found = which(executable, path=env.get("PATH") or os.defpath)
            resolved = None if found is None else os.path.realpath(found)
        if resolved is None or not any(
            fnmatch.fnmatchcase(os.path.normcase(resolved), os.path.normcase(str(rule)))
            for rule in path_rules
        ):
            return "path_not_allowlisted"
    return None


@dataclass
class CandidateRunnerExecution:
    """Mutable execution record; ``to_dict()`` is what the validator sees."""

    language_runner: str
    build_system: str | None
    execution_environment: dict
    dependency_locks: list[dict] = field(default_factory=list)
    toolchain: dict | None = None
    build: dict | None = None
    runner: dict | None = None
    artifacts: list[dict] = field(default_factory=list)
    failure_reason: str | None = None
    failure_detail: str | None = None
    scorer_process_started: bool = False
    elapsed_sec: float = 0.0
    primary_path: Path | None = None

    @property
    def ok(self) -> bool:
        return self.failure_reason is None

    def fail(self, reason: str, detail: str) -> "CandidateRunnerExecution":
        assert reason in FAILURE_REASONS, reason
        self.failure_reason = reason
        self.failure_detail = redact_sensitive_text(detail)[:500]
        return self

    def to_dict(self) -> dict:
        return {
            "schema": CANDIDATE_RUNNER_EXECUTION_SCHEMA,
            "language_runner": self.language_runner,
            "build_system": self.build_system,
            "execution_environment": dict(self.execution_environment),
            "dependency_locks": [dict(item) for item in self.dependency_locks],
            "toolchain": None if self.toolchain is None else dict(self.toolchain),
            "build": None if self.build is None else dict(self.build),
            "runner": None if self.runner is None else dict(self.runner),
            "artifacts": [dict(item) for item in self.artifacts],
            "status": "completed" if self.ok else "failed",
            "failure_reason": self.failure_reason,
            "failure_detail": self.failure_detail,
            "scorer_process_started": self.scorer_process_started,
            "elapsed_sec": round(self.elapsed_sec, 6),
            "boundary_note": (
                "local subprocess is not a security sandbox"
                if self.execution_environment.get("type") == HOST_EXECUTION_ENVIRONMENT
                else "isolation requested from the OCI runtime; not independently verified"
            ),
            "validator_contract": "validator evaluate(code, workspace, stage) reads stage['candidate_runner']",
        }


class _CommandBlocked(Exception):
    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


class _Environment:
    """One execution environment: host subprocess or OCI container."""

    type: str
    on_unmeasured_process: Callable[[], None] | None = None

    def workspace_token(self) -> str:  # pragma: no cover - abstract
        raise NotImplementedError

    def primary_token(self, relative: str) -> str:  # pragma: no cover - abstract
        raise NotImplementedError

    def run(self, argv: list[str], timeout_sec: float, *, writable: bool) -> ProcessOutcome:
        raise NotImplementedError  # pragma: no cover - abstract


class _HostEnvironment(_Environment):
    type = HOST_EXECUTION_ENVIRONMENT

    def __init__(
        self,
        root: Path,
        env: dict[str, str],
        run_process: HostProcessRunner,
        policy: Mapping[str, object] | None,
        which: Callable[..., str | None],
    ) -> None:
        self._root = root
        self._env = env
        self._run_process = run_process
        self._policy = policy
        self._which = which

    def workspace_token(self) -> str:
        return str(self._root)

    def primary_token(self, relative: str) -> str:
        return str(self._root.joinpath(*relative.split("/")))

    def run(self, argv: list[str], timeout_sec: float, *, writable: bool) -> ProcessOutcome:
        del writable
        reason = authorize_host_command(argv, self._policy, env=self._env, which=self._which)
        if reason is not None:
            raise _CommandBlocked(reason)
        child_timeout = (self._policy or {}).get("child_timeout_sec")
        if isinstance(child_timeout, (int, float)) and not isinstance(child_timeout, bool):
            timeout_sec = min(timeout_sec, float(child_timeout))
        started = time.perf_counter()
        try:
            outcome = self._run_process(argv, self._root, timeout_sec, dict(self._env))
        except OSError as exc:
            return ProcessOutcome(
                None, "", "", spawn_error=f"{type(exc).__name__}: {exc.strerror or exc}"
            )
        if not outcome.elapsed_sec:
            outcome = ProcessOutcome(
                outcome.returncode, outcome.stdout, outcome.stderr, outcome.timed_out,
                time.perf_counter() - started, outcome.cleanup, outcome.spawn_error,
            )
        return outcome


class _RestrictedHostEnvironment(_HostEnvironment):
    """Host subprocesses through :func:`restricted_worker.launch_restricted`."""

    type = HOST_RESTRICTED_EXECUTION_ENVIRONMENT

    def __init__(
        self,
        root: Path,
        env: dict[str, str],
        declaration: Mapping,
        policy: Mapping[str, object] | None,
        which: Callable[..., str | None],
    ) -> None:
        super().__init__(root, env, run_owned_host_process, policy, which)
        self._declaration = dict(declaration)

    def _worker_policy(self, timeout_sec: float) -> RestrictedWorkerPolicy:
        decl = self._declaration
        max_processes = decl.get("max_processes")
        limits = RestrictedWorkerLimits(
            cpu_seconds=int(decl["cpu_seconds"]),
            memory_bytes=int(decl["memory_mb"]) * 1024 * 1024,
            max_open_files=int(decl["max_open_files"]),
            max_processes=None if max_processes is None else int(max_processes),
            max_file_bytes=int(decl["max_file_mb"]) * 1024 * 1024,
            max_output_bytes=int(decl["max_output_mb"]) * 1024 * 1024,
            wall_timeout_sec=max(0.001, float(timeout_sec)),
        )
        return RestrictedWorkerPolicy(
            limits=limits,
            network=NETWORK_DENY,
            require_network_isolation=bool(decl["require_network_isolation"]),
        )

    def run(self, argv: list[str], timeout_sec: float, *, writable: bool) -> ProcessOutcome:
        del writable
        reason = authorize_host_command(argv, self._policy, env=self._env, which=self._which)
        if reason is not None:
            raise _CommandBlocked(reason)
        child_timeout = (self._policy or {}).get("child_timeout_sec")
        if isinstance(child_timeout, (int, float)) and not isinstance(child_timeout, bool):
            timeout_sec = min(timeout_sec, float(child_timeout))
        if self.on_unmeasured_process is not None:
            self.on_unmeasured_process()
        result = launch_restricted(
            argv,
            policy=self._worker_policy(timeout_sec),
            cwd=self._root,
            env=self._env,
        )
        reason = result.failure_reason
        return ProcessOutcome(
            result.returncode,
            result.stdout,
            result.stderr,
            timed_out=result.timed_out,
            elapsed_sec=result.elapsed_sec,
            cleanup={"action": "kill_process_tree", "pid_scope": "owned"} if result.timed_out else {},
            spawn_error=result.spawn_error,
            isolation=result.isolation,
            limit_reason=(
                None
                if reason in (None, "restricted_worker_nonzero_exit",
                              "restricted_worker_wall_timeout", "restricted_worker_spawn_error")
                else reason
            ),
        )


class _OciEnvironment(_Environment):
    type = OCI_EXECUTION_ENVIRONMENT

    def __init__(self, root: Path, declaration: Mapping, factory: OciRunnerFactory) -> None:
        self._root = root
        self._declaration = declaration
        self._factory = factory
        self._runners: dict[bool, OciCandidateRunner] = {}
        self.runtime_record: dict | None = None
        self.boundary: dict | None = None

    def workspace_token(self) -> str:
        return CONTAINER_WORKSPACE_PATH

    def primary_token(self, relative: str) -> str:
        return f"{CONTAINER_WORKSPACE_PATH}/{relative}"

    def _config(self, runtime: str, writable: bool) -> OciSandboxConfig:
        declaration = self._declaration
        return OciSandboxConfig(
            image=str(declaration["image"]),
            runtime=runtime,
            strict_image_digest=True,
            require_rootless=True,
            memory_limit_mb=int(declaration["memory_mb"]),
            cpu_quota=float(declaration["cpus"]),
            pids_limit=int(declaration["pids_limit"]),
            tmpfs_size_mb=int(declaration["tmpfs_mb"]),
            tmpfs_noexec=not bool(declaration["tmpfs_exec"]),
            workspace_writable=writable,
        )

    def select_runtime(self) -> None:
        """Pick the first available rootless runtime; raise if none (no host fallback)."""
        errors: list[str] = []
        for runtime in self._declaration["runtime_candidates"]:
            runner = self._factory(self._config(runtime, writable=False))
            try:
                detected = runner.runtime()
            except OciRuntimeUnavailableError as exc:
                errors.append(f"{runtime}: {exc}")
                continue
            self._runners[False] = runner
            self._selected = runtime
            self.runtime_record = {
                "name": detected.name,
                "rootless": detected.rootless,
                "version": redact_sensitive_text(detected.version)[:200],
            }
            return
        raise OciRuntimeUnavailableError("; ".join(errors) or "no OCI runtime candidates")

    def run(self, argv: list[str], timeout_sec: float, *, writable: bool) -> ProcessOutcome:
        runner = self._runners.get(writable)
        if runner is None:
            runner = self._factory(self._config(self._selected, writable=writable))
            self._runners[writable] = runner
        started = time.perf_counter()
        if self.on_unmeasured_process is not None:
            self.on_unmeasured_process()
        result: OciRunResult = runner.run(self._root, argv, timeout_sec=timeout_sec)
        if self.boundary is None and result.boundary:
            self.boundary = dict(result.boundary)
        return ProcessOutcome(
            result.returncode,
            result.stdout,
            result.stderr,
            timed_out=result.timed_out,
            elapsed_sec=time.perf_counter() - started,
            cleanup={k: v for k, v in result.cleanup.items() if k != "argv"},
        )


def _default_oci_runner_factory(config: OciSandboxConfig) -> OciCandidateRunner:
    return OciCandidateRunner(config)


class CandidateRunnerExecutor:
    """Build and run one candidate for one ``candidate_runner`` stage."""

    def __init__(
        self,
        language_runners: Sequence[Mapping],
        build_systems: Sequence[Mapping],
        *,
        host_process_runner: HostProcessRunner = run_owned_host_process,
        oci_runner_factory: OciRunnerFactory = _default_oci_runner_factory,
        output_max_chars: int = DEFAULT_OUTPUT_MAX_CHARS,
        python_executable: str | None = None,
        which: Callable[..., str | None] = shutil.which,
        external_command_policy: Mapping[str, object] | None = None,
    ) -> None:
        self._policy = None if external_command_policy is None else dict(external_command_policy)
        self._languages = {str(item["language"]): dict(item) for item in language_runners}
        self._builds = {str(item["name"]): dict(item) for item in build_systems}
        self._host_process_runner = host_process_runner
        self._oci_runner_factory = oci_runner_factory
        self._output_max_chars = int(output_max_chars)
        self._python = python_executable or sys.executable
        self._which = which

    def execution_environment_type(self, stage: Mapping) -> str:
        build_id = stage.get("build_system")
        if build_id is None:
            return HOST_EXECUTION_ENVIRONMENT
        return str(self._builds[str(build_id)]["execution_environment"]["type"])

    def execute(
        self,
        workspace: CandidateWorkspace,
        stage: Mapping,
        root: Path,
        *,
        timeout_sec: float,
        env: dict[str, str],
        on_unmeasured_process: Callable[[], None] | None = None,
    ) -> CandidateRunnerExecution:
        """Materialize ``workspace`` at ``root`` then build and run it.

        ``root`` must not exist yet; it is left in place (with build outputs)
        so the caller can score the candidate from it.
        """
        started = time.perf_counter()
        language = self._languages[str(stage["language_runner"])]
        build_id = stage.get("build_system")
        build = None if build_id is None else self._builds[str(build_id)]
        environment_decl = (
            {"type": HOST_EXECUTION_ENVIRONMENT}
            if build is None
            else dict(build["execution_environment"])
        )
        record = CandidateRunnerExecution(
            language_runner=str(language["language"]),
            build_system=None if build is None else str(build["name"]),
            execution_environment={"type": environment_decl["type"]},
        )
        try:
            self._execute(workspace, language, build, environment_decl, root,
                          record, started, float(timeout_sec), env, on_unmeasured_process)
        finally:
            record.elapsed_sec = time.perf_counter() - started
        return record

    def _execute(
        self,
        workspace: CandidateWorkspace,
        language: Mapping,
        build: Mapping | None,
        environment_decl: Mapping,
        root: Path,
        record: CandidateRunnerExecution,
        started: float,
        timeout_sec: float,
        env: dict[str, str],
        on_unmeasured_process: Callable[[], None] | None,
    ) -> None:
        primary_path = workspace.materialize(root)
        record.primary_path = primary_path
        primary_rel = primary_path.relative_to(root).as_posix()
        files = _relative_files(root)
        patterns = list(language.get("file_patterns") or [])
        if patterns and not any(_matches(primary_rel, p) for p in patterns):
            record.fail(
                "candidate_runner_workspace_mismatch",
                f"primary file {primary_rel!r} does not match language runner "
                f"file_patterns {patterns}",
            )
            return
        if build is not None:
            missing = [
                pattern for pattern in build.get("build_files") or []
                if not any(_matches(item, pattern) for item in files)
            ]
            if missing:
                record.fail(
                    "candidate_runner_workspace_mismatch",
                    f"build_files not present in workspace: {missing}",
                )
                return
            if not self._verify_locks(build, root, record):
                return

        if environment_decl["type"] == OCI_EXECUTION_ENVIRONMENT:
            oci = _OciEnvironment(root, environment_decl, self._oci_runner_factory)
            try:
                oci.select_runtime()
            except OciRuntimeUnavailableError as exc:
                record.fail(
                    "candidate_runner_oci_runtime_unavailable",
                    f"no rootless OCI runtime available; refusing host fallback: {exc}",
                )
                return
            record.execution_environment.update({
                "image": environment_decl["image"],
                "runtime": oci.runtime_record,
                "network": "none",
                "pull_policy": "never",
            })
            environment: _Environment = oci
        elif environment_decl["type"] == HOST_RESTRICTED_EXECUTION_ENVIRONMENT:
            environment = _RestrictedHostEnvironment(
                root, env, environment_decl, self._policy, self._which
            )
            record.execution_environment.update({
                key: environment_decl[key]
                for key in ("network", "require_network_isolation", "cpu_seconds",
                            "memory_mb", "max_open_files", "max_processes",
                            "max_file_mb", "max_output_mb")
            })
            record.execution_environment["security_sandbox"] = False
        else:
            environment = _HostEnvironment(
                root, env, self._host_process_runner, self._policy, self._which
            )

        environment.on_unmeasured_process = on_unmeasured_process

        substitutions = {
            "{python}": self._python,
            "{workspace}": environment.workspace_token(),
            "{primary}": environment.primary_token(primary_rel),
        }
        try:
            if build is not None and build.get("toolchain_candidates"):
                toolchain = self._resolve_toolchain(
                    build, environment, substitutions, record, started, timeout_sec, env
                )
                if toolchain is None:
                    return
                substitutions["{toolchain}"] = toolchain
            if build is not None and build.get("build_command"):
                outcome = environment.run(
                    _expand(build["build_command"], substitutions),
                    _remaining(timeout_sec, started),
                    writable=True,
                )
                record.build = self._process_record(build["build_command"], outcome)
                if outcome.spawn_error:
                    record.fail("candidate_runner_spawn_error", f"build: {outcome.spawn_error}")
                    return
                if outcome.limit_reason:
                    record.fail(outcome.limit_reason, f"build: {outcome.limit_reason}")
                    return
                if outcome.timed_out:
                    record.fail("candidate_build_timeout", "build command timed out")
                    return
                if outcome.returncode != 0:
                    record.fail(
                        "candidate_runner_build_failed",
                        f"build command exited with {outcome.returncode}",
                    )
                    return
                if not self._record_artifacts(build, root, record):
                    return
            outcome = environment.run(
                _expand(language["runner_command"], substitutions),
                _remaining(timeout_sec, started),
                writable=False,
            )
        except _CommandBlocked as exc:
            record.fail(
                "candidate_runner_command_blocked",
                f"external_command_policy blocked a host command: {exc.reason}",
            )
            return
        except OciSandboxError as exc:
            record.fail("candidate_runner_oci_launch_refused", str(exc))
            return
        finally:
            if isinstance(environment, _OciEnvironment) and environment.boundary:
                record.execution_environment["boundary"] = environment.boundary
        record.runner = self._process_record(language["runner_command"], outcome)
        if outcome.spawn_error:
            record.fail("candidate_runner_spawn_error", f"runner: {outcome.spawn_error}")
        elif outcome.limit_reason:
            record.fail(outcome.limit_reason, f"runner: {outcome.limit_reason}")
        elif outcome.timed_out:
            record.fail("candidate_runner_timeout", "runner command timed out")
        elif outcome.returncode != 0:
            record.fail(
                "candidate_runner_run_failed",
                f"runner command exited with {outcome.returncode}",
            )

    def _verify_locks(self, build: Mapping, root: Path, record: CandidateRunnerExecution) -> bool:
        ok = True
        for relative, expected in (build.get("dependency_lock_sha256") or {}).items():
            path = root.joinpath(*relative.split("/"))
            entry: dict[str, object] = {"path": relative, "expected_sha256": expected}
            if is_path_link(path):
                entry.update(status="link_rejected", actual_sha256=None)
            elif not path.is_file():
                entry.update(status="missing", actual_sha256=None)
            else:
                actual = _file_sha256(path)
                entry.update(
                    status="match" if actual == expected else "mismatch",
                    actual_sha256=actual,
                )
            record.dependency_locks.append(entry)
            ok = ok and entry["status"] == "match"
        if not ok:
            bad = [e["path"] for e in record.dependency_locks if e["status"] != "match"]
            record.fail(
                "candidate_runner_lock_mismatch",
                f"dependency lock files do not match pinned sha256: {bad}",
            )
        return ok

    def _resolve_toolchain(
        self,
        build: Mapping,
        environment: _Environment,
        substitutions: dict[str, str],
        record: CandidateRunnerExecution,
        started: float,
        timeout_sec: float,
        env: dict[str, str],
    ) -> str | None:
        attempts: list[dict] = []
        for candidate in build["toolchain_candidates"]:
            if environment.type == HOST_EXECUTION_ENVIRONMENT:
                resolved = self._which(candidate, path=env.get("PATH") or os.defpath)
                if resolved is None:
                    attempts.append({"candidate": candidate, "status": "not_found"})
                    continue
                token = resolved
            else:
                token = candidate
            version_argv = _expand(
                build["toolchain_version_command"], {**substitutions, "{toolchain}": token}
            )
            outcome = environment.run(
                version_argv,
                min(_TOOLCHAIN_PROBE_TIMEOUT_SEC, _remaining(timeout_sec, started)),
                writable=False,
            )
            if outcome.spawn_error or outcome.timed_out or outcome.returncode != 0:
                attempts.append({
                    "candidate": candidate,
                    "status": "probe_failed",
                    "returncode": outcome.returncode,
                    "timed_out": outcome.timed_out,
                })
                continue
            identity: dict[str, object] = {
                "candidate": candidate,
                "executable_basename": PurePosixPath(token.replace("\\", "/")).name,
                "version_output_sha256": toolchain_version_output_sha256(
                    outcome.stdout, outcome.stderr
                ),
                "executable_sha256": None,
            }
            if environment.type == HOST_EXECUTION_ENVIRONMENT:
                identity["executable_sha256"] = _file_sha256(Path(token))
            record.toolchain = {"selected": identity, "attempts": attempts}
            mismatches = [
                key for key, pinned in (
                    ("executable_sha256", build.get("toolchain_executable_sha256")),
                    ("version_output_sha256", build.get("toolchain_version_output_sha256")),
                )
                if pinned is not None and identity[key] != pinned
            ]
            if mismatches:
                record.fail(
                    "candidate_runner_toolchain_mismatch",
                    f"toolchain {candidate!r} does not match pinned {mismatches}",
                )
                return None
            return token
        record.toolchain = {"selected": None, "attempts": attempts}
        record.fail(
            "candidate_runner_toolchain_unavailable",
            f"no usable toolchain among {list(build['toolchain_candidates'])}",
        )
        return None

    def _record_artifacts(self, build: Mapping, root: Path, record: CandidateRunnerExecution) -> bool:
        patterns = list(build.get("artifact_patterns") or [])
        if not patterns:
            return True
        files = _relative_files(root)
        missing = [p for p in patterns if not any(_matches(item, p) for item in files)]
        matched = [item for item in files if any(_matches(item, p) for p in patterns)]
        for relative in matched[:MAX_RECORDED_ARTIFACTS]:
            path = root.joinpath(*relative.split("/"))
            record.artifacts.append({
                "path": relative,
                "sha256": _file_sha256(path),
                "bytes": path.stat().st_size,
            })
        if missing:
            record.fail(
                "candidate_runner_build_artifact_missing",
                f"build produced no files for artifact_patterns {missing}",
            )
            return False
        return True

    def _process_record(self, template: Sequence[str], outcome: ProcessOutcome) -> dict:
        stdout, stdout_truncated = _bounded(outcome.stdout, self._output_max_chars)
        stderr, stderr_truncated = _bounded(outcome.stderr, self._output_max_chars)
        process = {
            "schema": CANDIDATE_RUNNER_PROCESS_SCHEMA,
            # Declared template only: expanded argv would leak host paths.
            "command_template": list(template),
            "returncode": outcome.returncode,
            "timed_out": outcome.timed_out,
            "elapsed_sec": round(outcome.elapsed_sec, 6),
            "stdout": stdout,
            "stderr": stderr,
            "stdout_truncated": stdout_truncated,
            "stderr_truncated": stderr_truncated,
            "spawn_error": outcome.spawn_error,
            "cleanup": dict(outcome.cleanup),
        }
        # Optional field, present only for host_restricted_v1 processes.
        if outcome.isolation is not None:
            process["isolation"] = outcome.isolation
        return process


def _expand(template: Sequence[str], substitutions: Mapping[str, str]) -> list[str]:
    argv: list[str] = []
    for token in template:
        for placeholder, value in substitutions.items():
            token = token.replace(placeholder, value)
        argv.append(token)
    return argv


def _remaining(timeout_sec: float, started: float) -> float:
    return max(0.001, timeout_sec - (time.perf_counter() - started))


__all__ = [
    "CANDIDATE_RUNNER_EXECUTION_SCHEMA",
    "CANDIDATE_RUNNER_EXECUTION_STATUS",
    "CANDIDATE_RUNNER_PROCESS_SCHEMA",
    "COMMAND_PLACEHOLDERS",
    "EXECUTION_ENVIRONMENTS",
    "FAILURE_REASONS",
    "HOST_EXECUTION_ENVIRONMENT",
    "HOST_RESTRICTED_EXECUTION_ENVIRONMENT",
    "OCI_EXECUTION_ENVIRONMENT",
    "CandidateRunnerConfigError",
    "CandidateRunnerExecution",
    "CandidateRunnerExecutor",
    "ProcessOutcome",
    "normalize_build_systems",
    "normalize_execution_environment",
    "normalize_language_runners",
    "authorize_host_command",
    "run_owned_host_process",
    "validate_stage_bindings",
]
