"""Explicit policy and telemetry for evaluator-spawned external commands.

Evaluators run validators in a local subprocess.  This module provides a
deliberately smaller, Python-level interposition boundary that a runner can
install *inside* such a process with :func:`install_external_command_policy`.
It is useful for making ordinary ``subprocess``/``os``/``ctypes`` launch calls
auditable, for authorizing them against command/path allowlists (resolved
against the child's ``cwd`` and ``PATH`` environment), and for stopping
accidental child-process fan-out.

This is **not** an OS security sandbox.  Native code, references captured
before installation (for example ``from subprocess import Popen``), and
kernel-level escape paths remain outside this contract; the telemetry reports
them as ``unsupported`` rather than claiming enforcement.  Telemetry keeps
basenames and hashes, never absolute paths or credential-shaped text.
"""

from __future__ import annotations

import atexit
import ctypes
import fnmatch
import hashlib
import json
import inspect
import os
from pathlib import Path
import re
import shlex
import shutil
import signal
import subprocess
import threading
import time
from collections.abc import Mapping
from ctypes import wintypes
from enum import Enum
from typing import Any, Callable, TypeVar

from libreevolve.core.evidence_partition import HeldOutIsolationError, require_public_paths


EXTERNAL_COMMAND_POLICY_SCHEMA = "libreevolve.external_command_policy.v1"
EXTERNAL_COMMAND_POLICY_VERSION = 1
EXTERNAL_COMMAND_TELEMETRY_SCHEMA = "libreevolve.external_command_telemetry.v1"

_POPEN_SIGNATURE = inspect.signature(subprocess.Popen)

_DEFAULT_MAX_CHILDREN = 32
_MAX_CHILDREN = 4096
_DEFAULT_MAX_TELEMETRY_EVENTS = 128
_MAX_TELEMETRY_EVENTS = 1024
_MAX_TREE_PIDS = 256
_MAX_RULE_CHARS = 512
_MAX_POLICY_TEXT_CHARS = 20_000
_DIAGNOSTIC_MAX_CHARS = 500
_ABSOLUTE_PATH_RE = re.compile(
    r"(?:(?:[A-Za-z]:[\\/])|(?:/(?!/))|(?:\\\\[^\\/\s]+[\\/][^\\/\s]+))"
    r"[^\s'\";,)]*"
)
_BACKSLASH_PATH_RE = re.compile(
    r"(?<![A-Za-z0-9_])(?:\.\.?[\\/]|[^\s'\";,)=]+[\\/])"
    r"[^\s'\";,)]*"
)
_SECRET_ASSIGNMENT_RE = re.compile(
    r"(?i)(?<![A-Za-z0-9])(?:api[_-]?(?:key|secret)|access[_-]?key|client[_-]?secret|"
    r"aws[_-]?secret[_-]?access[_-]?key|secret(?:[_-]?key)?|token|password|"
    r"passwd|pwd|authorization|credential(?:s)?|private[_-]?key)"
    r"\s*[:=]\s*(?:'[^'\r\n]*'?|\"[^\"\r\n]*\"?|[^\s,;]+)"
)
_BEARER_RE = re.compile(r"(?i)\b(?:authorization\s*:\s*)?bearer\s+[^\s,;]+")
_AUTHORIZATION_VALUE_RE = re.compile(r"(?i)\bauthorization\s*:\s*[^,;\r\n]+")
_PROVIDER_TOKEN_RE = re.compile(
    r"(?<![A-Za-z0-9])(?:sk(?:-proj)?|ghp|gho|ghu|ghs|ghr|github_pat|glpat|hf|"
    r"xox[abpcrs]?|xapp)[_-][A-Za-z0-9_-]{12,}\b",
    re.IGNORECASE,
)
_AWS_ACCESS_KEY_ID_RE = re.compile(
    r"(?<![A-Za-z0-9])(?:AKIA|ASIA)[A-Z0-9]{16}\b"
)
_PRIVATE_KEY_BLOCK_RE = re.compile(
    r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----.*?-----END [A-Z0-9 ]*PRIVATE KEY-----",
    re.DOTALL,
)

_JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x00002000
_JOB_OBJECT_EXTENDED_LIMIT_INFORMATION = 9


class _JobObjectBasicLimitInformation(ctypes.Structure):
    _fields_ = [
        ("PerProcessUserTimeLimit", ctypes.c_int64),
        ("PerJobUserTimeLimit", ctypes.c_int64),
        ("LimitFlags", wintypes.DWORD),
        ("MinimumWorkingSetSize", ctypes.c_size_t),
        ("MaximumWorkingSetSize", ctypes.c_size_t),
        ("ActiveProcessLimit", wintypes.DWORD),
        ("Affinity", ctypes.c_size_t),
        ("PriorityClass", wintypes.DWORD),
        ("SchedulingClass", wintypes.DWORD),
    ]


class _JobObjectExtendedLimitInformation(ctypes.Structure):
    _fields_ = [
        ("BasicLimitInformation", _JobObjectBasicLimitInformation),
        ("IoInfo", ctypes.c_uint64 * 6),
        ("ProcessMemoryLimit", ctypes.c_size_t),
        ("JobMemoryLimit", ctypes.c_size_t),
        ("PeakProcessMemoryUsed", ctypes.c_size_t),
        ("PeakJobMemoryUsed", ctypes.c_size_t),
    ]


class ExternalCommandPolicyError(ValueError):
    """Raised when an external-command policy or a checked command is invalid.

    This is the module's single validation error type: it covers malformed
    runtime policies here and any argv-level launch checks that share this
    module.  Launches refused at runtime raise :class:`ExternalCommandBlocked`
    (a ``PermissionError``) instead, so validators can catch denial without
    masking configuration errors.
    """


class ExternalCommandBlocked(PermissionError):
    """Raised before a child process or native loader is launched."""

    def __init__(self, diagnostic: Mapping[str, object]):
        self.diagnostic = dict(diagnostic)
        api = _safe_text(self.diagnostic.get("api", "external"), 80)
        reason = _safe_text(self.diagnostic.get("reason", "policy_denied"), 120)
        executable = _safe_text(
            self.diagnostic.get("requested_basename", "<unknown>"), 160
        )
        super().__init__(
            "external command blocked by policy: "
            f"api={api}; reason={reason}; executable={executable}"
        )



class ArtifactRole(Enum):
    CANDIDATE = "candidate"
    VERIFIER = "verifier"
    CONTROLLER = "controller"


class ArtifactKind(Enum):
    EDITABLE = "editable_workspace"
    VERIFIER_INPUT = "verifier_input"
    BUDGET = "budget_state"
    SEALED_EVIDENCE = "sealed_evidence"


class ArtifactOperation(Enum):
    READ = "read"
    WRITE = "write"


class ArtifactAccessDenied(PermissionError):
    """A mediated artifact request was refused without exposing its inputs."""


_ARTIFACT_ACCESS = {
    ArtifactRole.CANDIDATE: frozenset({
        (ArtifactKind.EDITABLE, ArtifactOperation.READ),
        (ArtifactKind.EDITABLE, ArtifactOperation.WRITE),
    }),
    ArtifactRole.VERIFIER: frozenset({
        (ArtifactKind.EDITABLE, ArtifactOperation.READ),
        (ArtifactKind.VERIFIER_INPUT, ArtifactOperation.READ),
        (ArtifactKind.BUDGET, ArtifactOperation.READ),
        (ArtifactKind.SEALED_EVIDENCE, ArtifactOperation.READ),
    }),
    ArtifactRole.CONTROLLER: frozenset({
        (kind, operation)
        for kind in ArtifactKind
        for operation in ArtifactOperation
        if (kind, operation) != (ArtifactKind.SEALED_EVIDENCE, ArtifactOperation.WRITE)
    }),
}

_ArtifactResult = TypeVar("_ArtifactResult")


def dispatch_artifact_operation(
    role: ArtifactRole,
    kind: ArtifactKind,
    operation: ArtifactOperation,
    path: str | os.PathLike[str],
    problem_dir: str | os.PathLike[str],
    callback: Callable[[], _ArtifactResult],
) -> _ArtifactResult:
    """Authorize trusted classifications, then invoke one mediated operation.

    The caller must bind role, kind, path, problem directory and callback to
    the actual operation; none may come from an untrusted worker. This is not
    filesystem interposition or protection against concurrent path changes.
    """
    if (
        type(role) is not ArtifactRole
        or type(kind) is not ArtifactKind
        or type(operation) is not ArtifactOperation
        or (kind, operation) not in _ARTIFACT_ACCESS[role]
        or not isinstance(path, (str, os.PathLike))
        or not isinstance(problem_dir, (str, os.PathLike))
    ):
        raise ArtifactAccessDenied("artifact operation denied")
    if role is ArtifactRole.CANDIDATE:
        try:
            require_public_paths(
                problem_dir, [path], label="artifact", reject_resolution_errors=True
            )
        except (HeldOutIsolationError, OSError, ValueError, TypeError, RuntimeError):
            raise ArtifactAccessDenied("artifact operation denied") from None
    return callback()

def default_external_command_policy() -> dict[str, object]:
    """Return the backwards-compatible, explicitly observable default.

    ``allow`` with empty allowlists preserves existing local evaluator
    behavior.  Shell entrypoints remain denied unless explicitly enabled.
    Callers that need a fail-closed evaluator can select ``mode: deny``.
    """

    return {
        "schema": EXTERNAL_COMMAND_POLICY_SCHEMA,
        "version": EXTERNAL_COMMAND_POLICY_VERSION,
        "mode": "allow",
        "command_allowlist": [],
        "path_allowlist": [],
        "allow_shell": False,
        "max_children": _DEFAULT_MAX_CHILDREN,
        "child_timeout_sec": None,
        "cpu_seconds": None,
        "memory_bytes": None,
        "max_telemetry_events": _DEFAULT_MAX_TELEMETRY_EVENTS,
    }


def normalize_external_command_policy(
    value: object | None,
    *,
    default: Mapping[str, object] | None = None,
    field: str = "external_command_policy",
) -> dict[str, object]:
    """Validate and normalize a policy mapping.

    Stage policies may provide only a subset when ``default`` is supplied;
    unspecified values inherit from the evaluator-level policy.
    """

    base = default_external_command_policy() if default is None else dict(default)
    if value is None:
        value = base
    if not isinstance(value, Mapping):
        raise ExternalCommandPolicyError(f"{field} must be a mapping")
    raw = dict(base)
    raw.update(dict(value))
    allowed = {
        "schema",
        "version",
        "mode",
        "command_allowlist",
        "path_allowlist",
        "allow_shell",
        "max_children",
        "child_timeout_sec",
        "cpu_seconds",
        "memory_bytes",
        "max_telemetry_events",
        # Friendly aliases are accepted so hand-written YAML remains clear.
        "commands",
        "paths",
        "timeout_sec",
        "max_processes",
        "process_count",
        "max_cpu_seconds",
        "max_memory_bytes",
        "telemetry_max_events",
    }
    unknown = sorted(str(key) for key in raw if key not in allowed)
    if unknown:
        raise ExternalCommandPolicyError(
            f"{field} has unsupported fields {unknown}"
        )
    aliases = {
        "commands": "command_allowlist",
        "paths": "path_allowlist",
        "timeout_sec": "child_timeout_sec",
        "max_processes": "max_children",
        "process_count": "max_children",
        "max_cpu_seconds": "cpu_seconds",
        "max_memory_bytes": "memory_bytes",
        "telemetry_max_events": "max_telemetry_events",
    }
    for alias, canonical in aliases.items():
        if alias in value:
            raw[canonical] = value[alias]
    schema = raw.get("schema", EXTERNAL_COMMAND_POLICY_SCHEMA)
    if schema != EXTERNAL_COMMAND_POLICY_SCHEMA:
        raise ExternalCommandPolicyError(
            f"{field}.schema must be {EXTERNAL_COMMAND_POLICY_SCHEMA!r}"
        )
    version = raw.get("version", EXTERNAL_COMMAND_POLICY_VERSION)
    if (
        isinstance(version, bool)
        or not isinstance(version, int)
        or version != EXTERNAL_COMMAND_POLICY_VERSION
    ):
        raise ExternalCommandPolicyError(
            f"{field}.version must be {EXTERNAL_COMMAND_POLICY_VERSION}"
        )
    mode = raw.get("mode", "allow")
    if not isinstance(mode, str) or mode.strip().lower() not in {"allow", "deny"}:
        raise ExternalCommandPolicyError(f"{field}.mode must be one of: allow, deny")
    mode = mode.strip().lower()

    def _rules(name: str) -> list[str]:
        rules = raw.get(name, [])
        if rules is None:
            rules = []
        if not isinstance(rules, (list, tuple)):
            raise ExternalCommandPolicyError(f"{field}.{name} must be a list")
        normalized: list[str] = []
        seen: set[str] = set()
        for index, item in enumerate(rules):
            if not isinstance(item, str) or not item.strip():
                raise ExternalCommandPolicyError(
                    f"{field}.{name}[{index}] must be a non-empty string"
                )
            rule = item.strip()
            if len(rule) > _MAX_RULE_CHARS:
                raise ExternalCommandPolicyError(
                    f"{field}.{name}[{index}] is too long"
                )
            if any(ord(char) < 32 or ord(char) == 127 for char in rule):
                raise ExternalCommandPolicyError(
                    f"{field}.{name}[{index}] contains control characters"
                )
            if rule not in seen:
                seen.add(rule)
                normalized.append(rule)
        return normalized

    allow_shell = raw.get("allow_shell", False)
    if not isinstance(allow_shell, bool):
        raise ExternalCommandPolicyError(f"{field}.allow_shell must be a boolean")

    max_children = raw.get("max_children", _DEFAULT_MAX_CHILDREN)
    if isinstance(max_children, bool) or not isinstance(max_children, int):
        raise ExternalCommandPolicyError(f"{field}.max_children must be an integer")
    if max_children < 1 or max_children > _MAX_CHILDREN:
        raise ExternalCommandPolicyError(
            f"{field}.max_children must be between 1 and {_MAX_CHILDREN}"
        )

    child_timeout = raw.get("child_timeout_sec")
    if child_timeout is not None:
        if isinstance(child_timeout, bool) or not isinstance(child_timeout, (int, float)):
            raise ExternalCommandPolicyError(
                f"{field}.child_timeout_sec must be a positive number or null"
            )
        if child_timeout <= 0 or child_timeout > 86_400:
            raise ExternalCommandPolicyError(
                f"{field}.child_timeout_sec must be > 0 and <= 86400"
            )
        child_timeout = float(child_timeout)

    def _optional_positive_int(name: str, maximum: int | None = None) -> int | None:
        number = raw.get(name)
        if number is None:
            return None
        if isinstance(number, bool) or not isinstance(number, int) or number < 1:
            raise ExternalCommandPolicyError(
                f"{field}.{name} must be a positive integer or null"
            )
        if maximum is not None and number > maximum:
            raise ExternalCommandPolicyError(
                f"{field}.{name} must be <= {maximum}"
            )
        return number

    cpu_seconds = _optional_positive_int("cpu_seconds", 86_400)
    memory_bytes = _optional_positive_int("memory_bytes", 1 << 40)
    max_events = raw.get("max_telemetry_events", _DEFAULT_MAX_TELEMETRY_EVENTS)
    if isinstance(max_events, bool) or not isinstance(max_events, int):
        raise ExternalCommandPolicyError(
            f"{field}.max_telemetry_events must be an integer"
        )
    if max_events < 1 or max_events > _MAX_TELEMETRY_EVENTS:
        raise ExternalCommandPolicyError(
            f"{field}.max_telemetry_events must be between 1 and {_MAX_TELEMETRY_EVENTS}"
        )
    return {
        "schema": EXTERNAL_COMMAND_POLICY_SCHEMA,
        "version": EXTERNAL_COMMAND_POLICY_VERSION,
        "mode": mode,
        "command_allowlist": _rules("command_allowlist"),
        "path_allowlist": _rules("path_allowlist"),
        "allow_shell": allow_shell,
        "max_children": max_children,
        "child_timeout_sec": child_timeout,
        "cpu_seconds": cpu_seconds,
        "memory_bytes": memory_bytes,
        "max_telemetry_events": max_events,
    }


def external_command_policy_metadata(value: object | None) -> dict[str, object]:
    """Return bounded, path-safe metadata suitable for run artifacts."""

    policy = normalize_external_command_policy(value)
    command_rules = list(policy["command_allowlist"])
    path_rules = list(policy["path_allowlist"])
    return {
        "schema": EXTERNAL_COMMAND_POLICY_SCHEMA,
        "version": EXTERNAL_COMMAND_POLICY_VERSION,
        "mode": policy["mode"],
        "allow_shell": policy["allow_shell"],
        "command_allowlist": {
            "count": len(command_rules),
            "sha256": _json_hash(command_rules),
        },
        "path_allowlist": {
            "count": len(path_rules),
            "sha256": _json_hash(path_rules),
            "absolute_paths_retained": False,
        },
        "limits": {
            "max_children": policy["max_children"],
            "child_timeout_sec": policy["child_timeout_sec"],
            "cpu_seconds": policy["cpu_seconds"],
            "memory_bytes": policy["memory_bytes"],
            "max_telemetry_events": policy["max_telemetry_events"],
        },
        "resource_enforcement": {
            "max_children": "launch_accounting_and_block",
            "child_timeout_sec": (
                "process_group_cleanup"
                if policy["child_timeout_sec"] is not None
                else "not_configured"
            ),
            "cpu_seconds": _resource_limit_status(
                policy["cpu_seconds"], "RLIMIT_CPU"
            ),
            "memory_bytes": _resource_limit_status(
                policy["memory_bytes"], "RLIMIT_AS"
            ),
        },
        "enforcement": {
            "python_subprocess_apis": "interposed",
            "python_os_launch_apis": "interposed",
            "ctypes_native_loader_apis": "interposed",
            "native_or_kernel_bypass": "unsupported",
            "os_security_sandbox": "unsupported",
            "metrics_authority": "problem_owned_validator_or_candidate_evaluate",
        },
    }


def _json_hash(value: object) -> str:
    payload = json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _resource_limit_status(value: object, resource_name: str) -> str:
    """Describe the resource limit only when this host can apply it."""

    if value is None:
        return "not_configured"
    if os.name == "nt":
        return "unsupported_windows"
    try:
        import resource
    except ImportError:
        return "unsupported_posix_resource_module_missing"
    if not hasattr(resource, resource_name):
        return f"unsupported_posix_missing_{resource_name}"
    return "posix_setrlimit"


def _safe_text(value: object, maximum: int = _DIAGNOSTIC_MAX_CHARS) -> str:
    text = str(value)
    # Preserve PEM delimiters while redacting multiline private-key material.
    # Converting control characters first would turn line breaks into literal
    # ``\\u....`` text and make the block matcher miss the key.
    text = _PRIVATE_KEY_BLOCK_RE.sub("[REDACTED_PRIVATE_KEY]", text)
    text = "".join(
        char if ord(char) >= 32 and ord(char) != 127 else f"\\u{ord(char):04x}"
        for char in text
    )
    text = _ABSOLUTE_PATH_RE.sub("[PATH_REDACTED]", text)
    text = _BACKSLASH_PATH_RE.sub("[PATH_REDACTED]", text)
    # Keep common credential-shaped values out of exception/telemetry strings.
    text = _BEARER_RE.sub("Bearer [REDACTED]", text)
    text = _AUTHORIZATION_VALUE_RE.sub("Authorization: [REDACTED]", text)
    text = _SECRET_ASSIGNMENT_RE.sub("[REDACTED]", text)
    text = _PROVIDER_TOKEN_RE.sub("[REDACTED]", text)
    text = _AWS_ACCESS_KEY_ID_RE.sub("[REDACTED]", text)
    if len(text) > maximum:
        text = text[: max(0, maximum - 15)] + "...<truncated>"
    return text


def _safe_error_text(value: object, maximum: int = _DIAGNOSTIC_MAX_CHARS) -> str:
    """Bound an exception message without retaining absolute command paths."""

    text = str(value)
    text = _ABSOLUTE_PATH_RE.sub("[PATH_REDACTED]", text)
    text = _BACKSLASH_PATH_RE.sub("[PATH_REDACTED]", text)
    return _safe_text(text, maximum)


def _portable_basename(value: object) -> str:
    """Extract a basename from either POSIX or Windows spelling."""

    text = os.fsdecode(value) if isinstance(value, (bytes, os.PathLike)) else str(value)
    text = text.strip().strip("'\"")
    text = text.rstrip("/\\")
    if not text:
        return "<unknown>"
    return re.split(r"[\\/]", text)[-1] or "<unknown>"


class _ManagedProcess:
    """Small proxy preserving the Popen interface used by subprocess helpers."""

    def __init__(self, process: subprocess.Popen, runtime: "ExternalCommandPolicyRuntime", event: dict[str, object]):
        self._process = process
        self._runtime = runtime
        self._event = event

    def __getattr__(self, name: str) -> object:
        return getattr(self._process, name)

    def __enter__(self) -> "_ManagedProcess":
        self._process.__enter__()
        return self

    def __exit__(self, *args: object) -> object:
        return self._process.__exit__(*args)


class _WindowsProcessApi:
    """Small pre-patch wrapper around the native Windows process-handle API."""

    _WAIT_OBJECT_0 = 0
    _WAIT_TIMEOUT = 0x102
    _WAIT_FAILED = 0xFFFFFFFF

    def __init__(self) -> None:
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        self._create_job_object = kernel32.CreateJobObjectW
        self._create_job_object.argtypes = [ctypes.c_void_p, ctypes.c_wchar_p]
        self._create_job_object.restype = ctypes.c_void_p
        self._set_information_job_object = kernel32.SetInformationJobObject
        self._set_information_job_object.argtypes = [
            ctypes.c_void_p,
            ctypes.c_int,
            ctypes.c_void_p,
            ctypes.c_ulong,
        ]
        self._set_information_job_object.restype = ctypes.c_int
        self._assign_process_to_job_object = kernel32.AssignProcessToJobObject
        self._assign_process_to_job_object.argtypes = [
            ctypes.c_void_p,
            ctypes.c_void_p,
        ]
        self._assign_process_to_job_object.restype = ctypes.c_int
        self._terminate_job_object = kernel32.TerminateJobObject
        self._terminate_job_object.argtypes = [ctypes.c_void_p, ctypes.c_uint]
        self._terminate_job_object.restype = ctypes.c_int
        self._close_handle = kernel32.CloseHandle
        self._close_handle.argtypes = [ctypes.c_void_p]
        self._close_handle.restype = ctypes.c_int
        self._get_process_id = kernel32.GetProcessId
        self._get_process_id.argtypes = [ctypes.c_void_p]
        self._get_process_id.restype = ctypes.c_ulong
        self._wait_for_single_object = kernel32.WaitForSingleObject
        self._wait_for_single_object.argtypes = [ctypes.c_void_p, ctypes.c_ulong]
        self._wait_for_single_object.restype = ctypes.c_ulong
        self._get_exit_code_process = kernel32.GetExitCodeProcess
        self._get_exit_code_process.argtypes = [
            ctypes.c_void_p,
            ctypes.POINTER(ctypes.c_ulong),
        ]
        self._get_exit_code_process.restype = ctypes.c_int
        self._terminate_process = kernel32.TerminateProcess
        self._terminate_process.argtypes = [ctypes.c_void_p, ctypes.c_uint]
        self._terminate_process.restype = ctypes.c_int

    def assign_kill_job(self, process_handle: int) -> int | None:
        """Assign a child to a kill-on-close job when the OS permits it."""

        job = self._create_job_object(None, None)
        if not job:
            return None
        info = _JobObjectExtendedLimitInformation()
        info.BasicLimitInformation.LimitFlags = (
            _JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        )
        if not self._set_information_job_object(
            job,
            _JOB_OBJECT_EXTENDED_LIMIT_INFORMATION,
            ctypes.byref(info),
            ctypes.sizeof(info),
        ) or not self._assign_process_to_job_object(
            job, ctypes.c_void_p(int(process_handle))
        ):
            self._close_handle(job)
            return None
        return int(job)

    def terminate_job(self, job: int) -> bool:
        return bool(self._terminate_job_object(ctypes.c_void_p(int(job)), 1))

    def close_handle(self, handle: int) -> bool:
        return bool(self._close_handle(ctypes.c_void_p(int(handle))))

    def pid(self, handle: int) -> int:
        value = int(self._get_process_id(ctypes.c_void_p(int(handle))))
        if value == 0:
            error = ctypes.get_last_error()
            raise OSError(error, "GetProcessId failed")
        return value

    def poll(self, handle: int) -> int | None:
        status = int(
            self._wait_for_single_object(ctypes.c_void_p(int(handle)), 0)
        )
        if status == self._WAIT_TIMEOUT:
            return None
        if status == self._WAIT_FAILED:
            error = ctypes.get_last_error()
            raise OSError(error, "WaitForSingleObject failed")
        code = ctypes.c_ulong()
        if not self._get_exit_code_process(
            ctypes.c_void_p(int(handle)), ctypes.byref(code)
        ):
            error = ctypes.get_last_error()
            raise OSError(error, "GetExitCodeProcess failed")
        return int(code.value)

    def wait(self, handle: int, timeout: float | None) -> int:
        if timeout is None:
            milliseconds = 0xFFFFFFFF
        else:
            milliseconds = max(0, min(0xFFFFFFFE, int(timeout * 1000)))
        status = int(
            self._wait_for_single_object(
                ctypes.c_void_p(int(handle)), milliseconds
            )
        )
        if status == self._WAIT_TIMEOUT:
            raise subprocess.TimeoutExpired(str(handle), timeout)
        if status == self._WAIT_FAILED:
            error = ctypes.get_last_error()
            raise OSError(error, "WaitForSingleObject failed")
        result = self.poll(handle)
        return 0 if result is None else result

    def kill(self, handle: int) -> None:
        if not self._terminate_process(ctypes.c_void_p(int(handle)), 1):
            error = ctypes.get_last_error()
            raise OSError(error, "TerminateProcess failed")


class _TrackedPid:
    """Process observer for asynchronous ``os.spawn*`` calls.

    POSIX ``P_NOWAIT`` returns a child PID.  Native Windows returns a process
    handle instead; using ``os.kill(handle, 0)`` treats that handle as a PID
    and incorrectly releases the policy slot immediately.  The optional
    Windows API adapter keeps both return conventions while exposing a common
    ``pid``/``poll``/``wait``/``kill`` surface to the runtime.
    """

    def __init__(
        self,
        process_id_or_handle: int,
        *,
        windows_api: _WindowsProcessApi | None = None,
    ):
        self._windows_api = windows_api
        self._handle = None
        if windows_api is not None:
            self._handle = int(process_id_or_handle)
            self.pid = windows_api.pid(self._handle)
        else:
            self.pid = int(process_id_or_handle)
        self.returncode: int | None = None
        self._finished = False

    def poll(self) -> int | None:
        if self._finished:
            return self.returncode
        if self._windows_api is not None:
            try:
                result = self._windows_api.poll(self._handle)
            except OSError:
                # A failed native observation does not establish that the
                # process settled.  Keep the slot active so max_children and
                # timeout cleanup fail closed; runner-exit cleanup can still
                # make a best-effort native termination attempt.
                return None
            if result is not None:
                self._finished = True
                self.returncode = result
            return result
        if os.name == "posix":
            waitid = getattr(os, "waitid", None)
            p_pid = getattr(os, "P_PID", None)
            wait_flags = getattr(os, "WEXITED", 0) | getattr(os, "WNOHANG", 0)
            wait_flags |= getattr(os, "WNOWAIT", 0)
            if waitid is not None and p_pid is not None and wait_flags:
                try:
                    status = waitid(p_pid, self.pid, wait_flags)
                except ChildProcessError:
                    self._finished = True
                    self.returncode = 0
                    return self.returncode
                except OSError:
                    status = None
                if status is not None and getattr(status, "si_pid", 0) == self.pid:
                    self._finished = True
                    self.returncode = int(getattr(status, "si_status", 0))
                    return self.returncode
            proc_stat = Path(f"/proc/{self.pid}/stat")
            try:
                fields = proc_stat.read_text(encoding="ascii")
            except OSError:
                # /proc is absent on macOS and can be unreadable in a
                # restricted runtime.  Use kill(pid, 0) only to distinguish a
                # definitely missing process; permission or other errors are
                # retained as unknown-active instead of inferred complete.
                try:
                    os.kill(self.pid, 0)
                except ProcessLookupError:
                    self._finished = True
                    self.returncode = 0
                    return self.returncode
                except PermissionError:
                    return None
                except OSError:
                    return None
                return None
            closing = fields.rfind(")")
            if closing >= 0:
                state_fields = fields[closing + 2 :].split()
                if state_fields and state_fields[0] == "Z":
                    self._finished = True
                    self.returncode = 0
                    return self.returncode
            return None
        try:
            os.kill(self.pid, 0)
        except OSError:
            self._finished = True
            self.returncode = 0
            return self.returncode
        return None

    def wait(self, timeout: float | None = None) -> int | None:
        if self._windows_api is not None:
            try:
                result = self._windows_api.wait(self._handle, timeout)
            except subprocess.TimeoutExpired:
                raise
            self._finished = True
            self.returncode = result
            return result
        started = time.monotonic()
        while self.poll() is None:
            if timeout is not None and time.monotonic() - started >= timeout:
                raise subprocess.TimeoutExpired(str(self.pid), timeout)
            time.sleep(0.02)
        return self.returncode

    def _close_failed_launch_handle(self) -> None:
        # Successful spawn returns this handle to its caller. On a failed
        # managed launch no caller receives it, so cleanup owns the close.
        if self._windows_api is not None and self._handle is not None:
            self._windows_api.close_handle(self._handle)
            self._handle = None

    def _reap_failed_launch(self) -> None:
        # Successful native spawn leaves wait ownership with its caller.
        # A failed managed launch never returns the PID, so this runtime
        # must consume the status that poll()/wait() only observed.
        if self._windows_api is None and os.name == "posix":
            try:
                os.waitpid(self.pid, 0)
            except ChildProcessError:
                pass  # Already reaped (for example, SIGCHLD is ignored).

    def kill(self) -> None:
        if self._windows_api is not None:
            self._windows_api.kill(self._handle)
        elif os.name == "nt":
            os.kill(self.pid, signal.SIGTERM)
        else:
            os.kill(self.pid, signal.SIGKILL)


class ExternalCommandPolicyRuntime:
    """Install Python-level launch interposition and collect bounded telemetry."""

    def __init__(self, policy: object, telemetry_path: str | os.PathLike[str] | None):
        self.policy = normalize_external_command_policy(policy)
        self.telemetry_path = None if telemetry_path is None else Path(telemetry_path)
        self._events: list[dict[str, object]] = []
        self._omitted_events = 0
        self._active: dict[int, dict[str, object]] = {}
        self._process_refs: dict[int, object] = {}
        self._process_jobs: dict[int, int] = {}
        self._active_peak = 0
        self._pending_launches = 0
        self._sequence = 0
        self._timeout_count = 0
        self._lock = threading.RLock()
        self._installed = False
        self._originals: dict[tuple[object, str], object] = {}
        # ``_launch_posix_async_spawn`` reuses the saved Popen implementation
        # so explicit child deadlines can retain a private process group.  On
        # Python 3.12 that Popen may call the process-global os.posix_spawn
        # symbol, which this policy has interposed.  A thread-local bypass
        # lets that implementation reach the saved native launcher without
        # recording a second event for the same PID.  Other evaluator threads
        # remain policy-visible while the nested call is in flight.
        self._posix_spawn_bypass = threading.local()
        # Build this adapter before ctypes loader interposition is installed;
        # it is runtime bookkeeping, not a validator-requested native load.
        self._windows_process_api = (
            _WindowsProcessApi() if os.name == "nt" else None
        )

    def install(self) -> "ExternalCommandPolicyRuntime":
        if self._installed:
            return self
        self._installed = True
        self._save_patch(subprocess, "Popen", self._popen)
        self._patch_os_launchers()
        self._patch_ctypes_loaders()
        # The runner can return from a validator while a daemon watcher is
        # still polling a child.  Cleanup must therefore run synchronously in
        # the process-exit hook before the final telemetry write.
        atexit.register(self._cleanup_at_exit)
        return self

    def _cleanup_at_exit(self) -> None:
        # With no per-child deadline, the default policy deliberately keeps
        # the validator's process-group inheritance.  A child that returned
        # from ``evaluate`` can still be draining inherited stdout/stderr;
        # killing it from the runner's exit hook would drop those diagnostics
        # and could make ``communicate()`` observe an empty stream.  The
        # evaluator owns the outer timeout group, so an outer timeout still
        # terminates these descendants.  Explicit child deadlines use private
        # groups and retain runner-exit cleanup here.
        if self.policy["child_timeout_sec"] is not None:
            self._cleanup_active_processes(reason="runner_exit")
        self.write_telemetry()

    def write_telemetry(self) -> dict[str, object]:
        payload = self.telemetry()
        if self.telemetry_path is not None:
            try:
                self.telemetry_path.parent.mkdir(parents=True, exist_ok=True)
                self.telemetry_path.write_text(
                    json.dumps(payload, sort_keys=True, ensure_ascii=True),
                    encoding="utf-8",
                )
            except OSError:
                # The evaluator parent records the missing/invalid telemetry
                # file.  Never replace a validator result with a logging error.
                pass
        return payload

    def telemetry(self) -> dict[str, object]:
        self._refresh_finished_processes()
        with self._lock:
            active = sorted(self._active)
            return {
                "schema": EXTERNAL_COMMAND_TELEMETRY_SCHEMA,
                "version": EXTERNAL_COMMAND_POLICY_VERSION,
                "policy": external_command_policy_metadata(self.policy),
                "enforcement": {
                    "python_api_interposition": True,
                    "native_loader_api_interposition": True,
                    "native_or_kernel_bypass": "unsupported",
                    "os_security_sandbox": "unsupported",
                },
                "accounting": {
                    "launch_attempts": self._sequence,
                    "allowed_launches": sum(
                        1 for item in self._events
                        if item.get("decision") == "allowed"
                        and item.get("accounting_role") != "delegating_wrapper"
                    ),
                    "blocked_launches": sum(
                        1 for item in self._events if item.get("decision") == "blocked"
                    ),
                    "launch_errors": sum(
                        1 for item in self._events if item.get("decision") == "launch_error"
                    ),
                    "timeout_count": self._timeout_count,
                    "active_children": len(active),
                    "active_children_peak": self._active_peak,
                    "process_tree_observation": "best_effort_os_process_table",
                    "active_child_pids": active,
                },
                "events": [_public_event(event) for event in self._events],
                "omitted_event_count": self._omitted_events,
                "bounded": True,
                "diagnostic_policy": "command_hashes_basename_only_redacted_bounded",
            }

    def _save_patch(self, owner: object, name: str, replacement: object) -> None:
        original = getattr(owner, name, None)
        if original is None:
            return
        self._originals[(owner, name)] = original
        setattr(owner, name, replacement)

    def _patch_os_launchers(self) -> None:
        for name in (
            "system",
            "popen",
            "posix_spawn",
            "posix_spawnp",
            "spawnv",
            "spawnve",
            "spawnvp",
            "spawnvpe",
            "spawnl",
            "spawnle",
            "spawnlp",
            "spawnlpe",
            "execv",
            "execve",
            "execvp",
            "execvpe",
            "execl",
            "execle",
            "execlp",
            "execlpe",
        ):
            original = getattr(os, name, None)
            if original is None:
                continue
            self._originals[(os, name)] = original

            def wrapper(*args: object, _name: str = name, **kwargs: object) -> object:
                return self._os_launch(_name, args, kwargs)

            setattr(os, name, wrapper)

    def _patch_ctypes_loaders(self) -> None:
        for name in ("CDLL", "WinDLL", "PyDLL"):
            original = getattr(ctypes, name, None)
            if original is None:
                continue
            self._originals[(ctypes, name)] = original

            def loader(*args: object, _name: str = name, _original: object = original, **kwargs: object) -> object:
                target = args[0] if args else kwargs.get("name")
                event, _ = self._authorize(
                    _name, [target], shell=False, search_path=False,
                    resolution_supported=_native_path_resolution_supported(target, self.policy),
                )
                self._record_nonprocess_allowed(event, _name, target)
                try:
                    return _original(*args, **kwargs)
                except Exception as exc:
                    event["decision"] = "launch_error"
                    event["launch_error"] = {
                        "exception_type": exc.__class__.__name__,
                        "message": _safe_error_text(exc),
                    }
                    self.write_telemetry()
                    raise

            setattr(ctypes, name, loader)

        # ``ctypes.cdll.LoadLibrary`` (and its platform-specific siblings)
        # retain the original loader class in ``LibraryLoader._dlltype``.
        # Patching only ``ctypes.CDLL`` therefore leaves this common native
        # loading path unobserved.  Interpose the bound loader methods too,
        # while calling their saved originals so a permitted load is still
        # handled by ctypes itself.
        for loader_name in ("cdll", "pydll", "windll"):
            library_loader = getattr(ctypes, loader_name, None)
            original_load_library = getattr(library_loader, "LoadLibrary", None)
            if library_loader is None or original_load_library is None:
                continue
            self._originals[(library_loader, "LoadLibrary")] = original_load_library

            def load_library(
                target: object,
                _loader_name: str = loader_name,
                _original: object = original_load_library,
            ) -> object:
                event, _ = self._authorize(
                    f"ctypes.{_loader_name}.LoadLibrary",
                    [target],
                    shell=False, search_path=False,
                    resolution_supported=_native_path_resolution_supported(target, self.policy),
                )
                self._record_nonprocess_allowed(
                    event,
                    f"ctypes.{_loader_name}.LoadLibrary",
                    target,
                )
                try:
                    return _original(target)
                except Exception as exc:
                    event["decision"] = "launch_error"
                    event["launch_error"] = {
                        "exception_type": exc.__class__.__name__,
                        "message": _safe_error_text(exc),
                    }
                    self.write_telemetry()
                    raise

            setattr(library_loader, "LoadLibrary", load_library)

    def _popen(self, *args: object, **kwargs: object) -> _ManagedProcess:
        # Popen permits positional executable/shell/cwd/env arguments. Bind
        # against its public signature before inspecting or modifying options.
        options = dict(_POPEN_SIGNATURE.bind(*args, **kwargs).arguments)
        command = options.get("args")
        shell = bool(options.get("shell", False))
        executable = options.get("executable")
        if executable is None:
            if shell:
                executable = _shell_executable()
            elif isinstance(command, (list, tuple)):
                executable = command[0] if command else None
            else:
                # A non-shell POSIX string is one executable, not shell text.
                executable = command
        ambiguous_windows_command = (
            os.name == "nt" and not shell
            and options.get("executable") is None
            and isinstance(command, (str, bytes))
        )
        event, _ = self._authorize(
            "subprocess.Popen", [executable], shell=shell, reserve=True,
            cwd=options.get("cwd"), env=options.get("env"),
            resolution_supported=not ambiguous_windows_command,
        )
        process = None
        try:
            event["argv"] = _public_command_provenance(_command_provenance(command))
            # Keep default outer-group inheritance; deadlines own a group.
            if os.name != "nt" and self.policy["child_timeout_sec"] is not None:
                options["start_new_session"] = True
            if os.name == "nt":
                flags = int(options.get("creationflags", 0))
                options["creationflags"] = flags | int(
                    getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
                )
            self._install_resource_limits(options)
            process = self._call_saved_popen(**options)
            event["decision"] = "allowed"
            event["pid"] = process.pid
            event["started_monotonic"] = time.monotonic()
            with self._lock:
                self._active[process.pid] = event
                self._process_refs[process.pid] = process
                self._assign_process_job(process.pid, process)
                self._active_peak = max(self._active_peak, len(self._active))
                self._release_launch_slot(event)
        except BaseException as exc:
            event["decision"] = "launch_error"
            event["launch_error"] = {
                "exception_type": exc.__class__.__name__,
                "message": _safe_error_text(exc),
            }
            if process is not None:
                self._abort_process_launch(process, event)
            self._append_event(event)
            self.write_telemetry()
            raise
        finally:
            self._release_launch_slot(event)
        self._append_event(event)
        self._start_process_watcher(process, event)
        return _ManagedProcess(process, self, event)

    def _authorize(
        self,
        api: str,
        command: object,
        *,
        shell: bool,
        reserve: bool = False,
        cwd: object = None,
        env: object = None,
        search_path: bool = True,
        resolution_supported: bool = True,
    ) -> tuple[dict[str, object], dict[str, object]]:
        with self._lock:
            return self._authorize_locked(
                api, command, shell=shell, reserve=reserve,
                cwd=cwd, env=env, search_path=search_path,
                resolution_supported=resolution_supported,
            )

    def _authorize_locked(
        self, api: str, command: object, *, shell: bool, reserve: bool,
        cwd: object, env: object, search_path: bool,
        resolution_supported: bool,
    ) -> tuple[dict[str, object], dict[str, object]]:
        provenance = _command_provenance(
            command, cwd=cwd, env=env, search_path=search_path,
        )
        reason = "allowed"
        allowed = True
        if shell and not bool(self.policy["allow_shell"]):
            allowed = False
            reason = "shell_invocation_denied"
        elif self.policy["mode"] == "deny":
            allowed = False
            reason = "policy_denied"
        elif reserve and self._active_count() + self._pending_launches >= int(self.policy["max_children"]):
            allowed = False
            reason = "max_children_exceeded"
        elif (not resolution_supported or provenance.get("_file_descriptor", False)) and (
            self.policy["command_allowlist"] or self.policy["path_allowlist"]
        ):
            allowed = False
            reason = "executable_resolution_unsupported"
        elif self.policy["command_allowlist"] and not _rule_matches(
            provenance.get("_requested_basename"), self.policy["command_allowlist"]
        ):
            allowed = False
            reason = "command_not_allowlisted"
        elif self.policy["path_allowlist"] and not _path_rules_match(
            provenance, self.policy["path_allowlist"]
        ):
            allowed = False
            reason = "path_not_allowlisted"
        event = {
            "sequence": self._next_sequence(),
            "api": _safe_text(api, 120),
            "decision": "allowed" if allowed else "blocked",
            "reason": reason,
            "shell": shell,
            "parent_pid": os.getpid(),
            "command": _public_command_provenance(provenance),
            "requested_basename": provenance.get("requested_basename", "<unknown>"),
        }
        if not allowed:
            self._append_event(event)
            self.write_telemetry()
            raise ExternalCommandBlocked(event)
        if reserve:
            self._pending_launches += 1
            event["_launch_slot"] = True
        return event, provenance

    def _release_launch_slot(self, event: dict[str, object]) -> None:
        with self._lock:
            if event.pop("_launch_slot", False):
                self._pending_launches -= 1

    def _active_count(self) -> int:
        # Authorization can run in the small window between a child exiting
        # and its watcher thread polling it.  Refresh first so a completed
        # native handle does not consume a new launch slot.
        self._refresh_finished_processes()
        with self._lock:
            return len(self._active)

    def _assign_process_job(self, pid: int, process: object) -> None:
        # The evaluator's outer validator job contains default-policy
        # descendants.  A second kill-on-close job here would terminate a
        # child as soon as this runner exits, even though the default policy
        # has no child deadline and should let inherited stdout drain.
        if (
            self._windows_process_api is None
            or self.policy["child_timeout_sec"] is None
        ):
            return
        handle = getattr(process, "_handle", None)
        if handle is None:
            return
        try:
            job = self._windows_process_api.assign_kill_job(int(handle))
        except (OSError, TypeError, ValueError):
            job = None
        if job is not None:
            self._process_jobs[pid] = job

    def _launch_posix_async_spawn(
        self,
        name: str,
        args: tuple[object, ...],
        kwargs: Mapping[str, object],
    ) -> object:
        """Launch a POSIX ``spawn*`` P_NOWAIT child in a private session.

        The ``os.spawn*`` API has no process-group option.  Reusing the saved
        Popen implementation for this asynchronous branch preserves its
        token-array and environment semantics while allowing the policy to
        guarantee that timeout and runner-exit cleanup reaches descendants.
        The caller still receives the documented integer PID.
        """

        if name.startswith("spawnv"):
            path = args[1] if len(args) > 1 else kwargs.get("path")
            argv = args[2] if len(args) > 2 else kwargs.get("argv", ())
            env = args[3] if len(args) > 3 else kwargs.get("env")
        else:
            path = args[1] if len(args) > 1 else kwargs.get("path")
            values = list(args[2:])
            if not values and "argv" in kwargs:
                values = list(kwargs["argv"] if isinstance(kwargs["argv"], (list, tuple)) else [kwargs["argv"]])
            env = values.pop() if name.endswith("e") and values else None
            argv = values
        if argv is None:
            argv = ()
        argv = list(argv) if isinstance(argv, (list, tuple)) else [argv]
        if not argv:
            raise ValueError("os.spawn* requires a non-empty argument vector")
        popen_kwargs: dict[str, object] = {
            # os.spawn* inherits descriptors; preserve that behavior for this
            # compatibility path rather than adopting Popen's close_fds
            # default.
            "close_fds": False,
        }
        if self.policy["child_timeout_sec"] is not None:
            popen_kwargs["start_new_session"] = True
        if env is not None:
            popen_kwargs["env"] = env
        # Every spawn variant selects the supplied file, not argv[0]. The
        # non-p variants do not search PATH, even for a bare relative name.
        if path is not None:
            path = os.fsdecode(path)
            if "p" not in name.removeprefix("spawn") and not os.path.dirname(path):
                path = os.path.join(os.curdir, path)
            popen_kwargs["executable"] = path
        self._install_resource_limits(popen_kwargs)
        return self._call_saved_popen(argv, **popen_kwargs)

    def _call_saved_popen(self, *args: object, **kwargs: object) -> object:
        """Call the saved Popen without re-recording its native fast path."""

        original_popen = self._originals[(subprocess, "Popen")]
        bypass_depth = int(getattr(self._posix_spawn_bypass, "depth", 0))
        self._posix_spawn_bypass.depth = bypass_depth + 1
        try:
            return original_popen(*args, **kwargs)
        finally:
            if bypass_depth:
                self._posix_spawn_bypass.depth = bypass_depth
            else:
                del self._posix_spawn_bypass.depth

    def _os_launch(self, name: str, args: tuple[object, ...], kwargs: dict[str, object]) -> object:
        if name in {"system", "popen"}:
            command = args[0] if args else kwargs.get("cmd", "")
            event, _ = self._authorize(
                f"os.{name}", [_shell_executable()], shell=True,
                reserve=name == "system",
            )
            original = self._originals[(os, name)]
            if name == "popen":
                event["accounting_role"] = "delegating_wrapper"
            try:
                event["argv"] = _public_command_provenance(_command_provenance(command))
                result = original(*args, **kwargs)
            except BaseException as exc:
                event["decision"] = "launch_error"
                event["launch_error"] = {
                    "exception_type": exc.__class__.__name__,
                    "message": _safe_error_text(exc),
                }
                raise
            finally:
                self._release_launch_slot(event)
                self._append_event(event)
                event["elapsed_sec"] = 0.0
                self.write_telemetry()
            return result
        is_spawn = name.startswith("spawn")
        is_posix_spawn = name in {"posix_spawn", "posix_spawnp"}
        is_exec = name.startswith("exec")
        if is_posix_spawn and int(getattr(self._posix_spawn_bypass, "depth", 0)):
            # This is the native launcher reached from a saved Popen call.
            # The outer Popen or os.spawn* operation owns authorization,
            # active-child accounting, and the public event; recording this
            # nested call would double-count its PID.
            original = self._originals[(os, name)]
            return original(*args, **kwargs)
        if is_spawn:
            command = args[1] if len(args) > 1 else kwargs.get("path")
        else:
            command = args[0] if args else kwargs.get("path")
        if name.endswith("e"):
            env = args[-1] if args and isinstance(args[-1], Mapping) else kwargs.get("env")
        elif is_posix_spawn:
            env = args[2] if len(args) > 2 else kwargs.get("env")
        else:
            env = None
        # libc posix_spawnp searches the caller's PATH, not its envp.
        if name == "posix_spawnp":
            env = None
        event, _ = self._authorize(
            f"os.{name}", [command], shell=False,
            reserve=is_spawn or is_posix_spawn, env=env,
            search_path="p" in name.removeprefix("posix_spawn").removeprefix("spawn").removeprefix("exec"),
        )
        original = self._originals[(os, name)]
        recorded = False
        asynchronous = False
        # A successful exec* call replaces this runner and never reaches the
        # normal finally block. Persist its allowed event before handing
        # control to the OS so telemetry is not left stale.
        if is_exec:
            event["exec_replaces_process"] = True
            event["elapsed_sec"] = 0.0
            self._append_event(event)
            recorded = True
            self.write_telemetry()
        process = None
        tracked = None
        raw_windows_handle = None
        try:
            if (
                is_spawn
                and _spawn_is_async(name, args, kwargs)
                and os.name == "posix"
            ):
                process = self._launch_posix_async_spawn(name, args, kwargs)
                result = process.pid
            else:
                if (
                    is_posix_spawn
                    and os.name == "posix"
                    and self.policy["child_timeout_sec"] is not None
                    and not bool(kwargs.get("setsid", False))
                    and "setpgroup" not in kwargs
                ):
                    # Force a private process group so SIGKILL reaches
                    # grandchildren when the policy cleans up the root.
                    kwargs = dict(kwargs)
                    kwargs["setpgroup"] = 0
                process = None
                result = original(*args, **kwargs)
                if os.name == "nt" and is_spawn and _spawn_is_async(name, args, kwargs):
                    raw_windows_handle = result
            event["decision"] = "allowed"
            if (is_spawn or is_posix_spawn) and isinstance(result, int):
                asynchronous = _spawn_is_async(name, args, kwargs)
                if asynchronous:
                    tracked = process
                    if tracked is None:
                        tracked = _TrackedPid(
                            result,
                            windows_api=self._windows_process_api
                            if os.name == "nt"
                            else None,
                        )
                    event["pid"] = tracked.pid
                    event["started_monotonic"] = time.monotonic()
                    with self._lock:
                        self._active[tracked.pid] = event
                        self._process_refs[tracked.pid] = tracked
                        self._assign_process_job(tracked.pid, tracked)
                        self._active_peak = max(self._active_peak, len(self._active))
                        self._release_launch_slot(event)
                    event["async_pid_tracking"] = True
                    self._append_event(event)
                    recorded = True
                    self._start_process_watcher(tracked, event)
                else:
                    event["pid"] = result
            return result
        except BaseException as exc:
            event["decision"] = "launch_error"
            event["launch_error"] = {
                "exception_type": exc.__class__.__name__,
                "message": _safe_error_text(exc),
            }
            owner = tracked if tracked is not None else process
            if owner is not None:
                self._abort_process_launch(owner, event)
            elif raw_windows_handle is not None:
                self._abort_windows_spawn_handle(raw_windows_handle, event)
            raise
        finally:
            self._release_launch_slot(event)
            if not recorded:
                self._append_event(event)
            if not asynchronous:
                event["elapsed_sec"] = 0.0
            self.write_telemetry()

    def _record_nonprocess_allowed(
        self, event: dict[str, object], api: str, target: object
    ) -> None:
        event["api"] = _safe_text(api, 120)
        event["decision"] = "allowed"
        event["command"] = _public_command_provenance(
            _command_provenance([target], search_path=False)
        )
        self._append_event(event)

    def _install_resource_limits(self, kwargs: dict[str, object]) -> None:
        cpu_seconds = self.policy["cpu_seconds"]
        memory_bytes = self.policy["memory_bytes"]
        if (cpu_seconds is None and memory_bytes is None) or os.name == "nt":
            return
        try:
            import resource
        except ImportError:
            return
        previous = kwargs.get("preexec_fn")

        def preexec() -> None:
            if callable(previous):
                previous()
            if cpu_seconds is not None and hasattr(resource, "RLIMIT_CPU"):
                resource.setrlimit(resource.RLIMIT_CPU, (int(cpu_seconds), int(cpu_seconds)))
            if memory_bytes is not None and hasattr(resource, "RLIMIT_AS"):
                resource.setrlimit(resource.RLIMIT_AS, (int(memory_bytes), int(memory_bytes)))
            # A CPU- or memory-limited child must never leave a core file
            # behind when it is killed by SIGXCPU or crashes (#645).
            if hasattr(resource, "RLIMIT_CORE"):
                try:
                    resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
                except (OSError, ValueError):
                    pass

        kwargs["preexec_fn"] = preexec

    def _start_process_watcher(self, process: object, event: dict[str, object]) -> None:
        try:
            thread = threading.Thread(
                target=self._watch_process,
                args=(process, event),
                name="libreevolve-child-policy",
                daemon=True,
            )
            thread.start()
        except BaseException as exc:
            # A successful native launch is not a successful managed launch
            # until its watcher exists. Do not leave a deadline-free child
            # running if the host cannot start the bookkeeping thread.
            event["decision"] = "launch_error"
            event["launch_error"] = {
                "exception_type": exc.__class__.__name__,
                "message": _safe_error_text(exc),
            }
            self._abort_process_launch(process, event)
            self.write_telemetry()
            raise

    def _abort_windows_spawn_handle(self, handle: int, event: dict[str, object]) -> None:
        # GetProcessId may fail before _TrackedPid can take ownership. The
        # native spawn result is already a live handle; it must not be lost.
        api = self._windows_process_api
        cleanup: dict[str, object] = {
            "attempted": api is not None,
            "method": "raw_windows_handle",
            "native_os_enforcement": False,
        }
        event["launch_failure_cleanup"] = cleanup
        if api is None:
            event["launch_cleanup_incomplete"] = True
            return
        try:
            api.kill(handle)
            api.wait(handle, 2.0)
            cleanup["native_os_enforcement"] = True
        except (OSError, subprocess.TimeoutExpired) as exc:
            cleanup["error"] = _safe_error_text(exc)
            event["launch_cleanup_incomplete"] = True
        finally:
            try:
                api.close_handle(handle)
            except OSError as exc:
                cleanup["close_error"] = _safe_error_text(exc)

    def _abort_process_launch(self, process: object, event: dict[str, object]) -> None:
        """Retain cleanup ownership across registration/watcher failures."""
        if event.get("_launch_cleanup_done"):
            return
        event["_launch_cleanup_done"] = True
        event["launch_failure_cleanup"] = self._kill_tree(process)
        try:
            process.wait(timeout=2.0)
        except (subprocess.TimeoutExpired, OSError):
            try:
                process.kill()
                process.wait(timeout=1.0)
            except (subprocess.TimeoutExpired, OSError):
                event["launch_cleanup_incomplete"] = True
        if process.poll() is not None:
            reap_failed_launch = getattr(process, "_reap_failed_launch", None)
            if callable(reap_failed_launch):
                try:
                    reap_failed_launch()
                except OSError as exc:
                    event["launch_cleanup_incomplete"] = True
                    event["launch_reap_error"] = _safe_error_text(exc)
            self._finish_process(
                process, event,
                started=float(event.get("started_monotonic", time.monotonic())),
            )
            close_failed_handle = getattr(process, "_close_failed_launch_handle", None)
            if callable(close_failed_handle):
                try:
                    close_failed_handle()
                except OSError as exc:
                    event["launch_handle_close_error"] = _safe_error_text(exc)

    def _watch_process(self, process: object, event: dict[str, object]) -> None:
        deadline = self.policy["child_timeout_sec"]
        started = float(event.get("started_monotonic", time.monotonic()))
        timed_out = False
        while process.poll() is None:
            if deadline is not None and time.monotonic() - started >= float(deadline):
                timed_out = True
                self._timeout_count += 1
                event["timed_out"] = True
                event["timeout_sec"] = float(deadline)
                event["timeout_cleanup"] = self._kill_tree(process)
                break
            time.sleep(0.02)
        if process.poll() is None:
            try:
                process.wait(timeout=2.0)
            except (subprocess.TimeoutExpired, OSError):
                try:
                    process.kill()
                except OSError:
                    pass
        self._finish_process(process, event, started=started)
        if timed_out:
            self.write_telemetry()

    def _refresh_finished_processes(self) -> None:
        for pid, process in list(self._process_refs.items()):
            if process.poll() is None:
                continue
            event = self._active.get(pid)
            if event is not None:
                self._finish_process(
                    process,
                    event,
                    started=float(event.get("started_monotonic", time.monotonic())),
                )

    def _cleanup_active_processes(self, *, reason: str) -> None:
        """Terminate and reap tracked children before the runner exits."""

        for pid, process in list(self._process_refs.items()):
            event = self._active.get(pid)
            if event is None or process.poll() is not None:
                continue
            cleanup = self._kill_tree(process)
            event["exit_cleanup"] = cleanup
            event["exit_cleanup_reason"] = reason
            try:
                process.wait(timeout=2.0)
            except (subprocess.TimeoutExpired, OSError, AttributeError):
                try:
                    process.kill()
                except (OSError, AttributeError):
                    pass
                try:
                    process.wait(timeout=1.0)
                except (subprocess.TimeoutExpired, OSError, AttributeError):
                    pass
            self._finish_process(
                process,
                event,
                started=float(event.get("started_monotonic", time.monotonic())),
            )

    def _finish_process(
        self,
        process: object,
        event: dict[str, object],
        *,
        started: float,
    ) -> None:
        with self._lock:
            if process.pid not in self._active:
                return
            event["returncode"] = process.returncode
            event["elapsed_sec"] = max(0.0, time.monotonic() - started)
            event["process_tree"] = _process_tree_snapshot(process.pid)
            job = self._process_jobs.pop(process.pid, None)
            if job is not None and self._windows_process_api is not None:
                try:
                    self._windows_process_api.close_handle(job)
                except OSError:
                    pass
            self._active.pop(process.pid, None)
            self._process_refs.pop(process.pid, None)

    def _kill_tree(self, process: object) -> dict[str, object]:
        result: dict[str, object] = {
            "attempted": True,
            "method": "process_group" if os.name != "nt" else "taskkill_tree",
            "pid": process.pid,
            "native_os_enforcement": False,
        }
        try:
            if os.name != "nt":
                os.killpg(process.pid, signal.SIGKILL)
                result["native_os_enforcement"] = True
            else:
                job = self._process_jobs.get(process.pid)
                if job is not None and self._windows_process_api is not None:
                    terminated = self._windows_process_api.terminate_job(job)
                    result["job_object"] = {
                        "attempted": True,
                        "terminated": terminated,
                    }
                    self._windows_process_api.close_handle(job)
                    self._process_jobs.pop(process.pid, None)
                    if terminated:
                        result["native_os_enforcement"] = True
                        result["returncode"] = 0
                        return result
                # ``subprocess.run`` resolves ``subprocess.Popen`` at call
                # time, so invoking it after Popen interposition would create
                # a policy event for our own cleanup command.  Use the saved
                # original Popen directly instead.
                original_popen = self._originals[(subprocess, "Popen")]
                taskkill = original_popen(
                    ["taskkill", "/PID", str(process.pid), "/T", "/F"],
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    creationflags=int(
                        getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
                    ),
                )
                taskkill_stdout = b""
                taskkill_stderr = b""
                try:
                    taskkill_stdout, taskkill_stderr = taskkill.communicate(timeout=5.0)
                finally:
                    if taskkill.poll() is None:
                        taskkill.kill()
                        taskkill_stdout, taskkill_stderr = taskkill.communicate()
                result["returncode"] = taskkill.returncode
                if taskkill.returncode != 0:
                    result["diagnostic"] = _safe_text(
                        (taskkill_stdout or b"").decode("utf-8", errors="replace")
                        + (taskkill_stderr or b"").decode("utf-8", errors="replace")
                    )
                result["native_os_enforcement"] = taskkill.returncode == 0
                if taskkill.returncode != 0:
                    try:
                        process.kill()
                        result["fallback"] = "direct_kill"
                        result["direct_kill"] = True
                    except OSError:
                        result["direct_kill"] = False
            result.setdefault("returncode", 0)
        except (OSError, subprocess.SubprocessError) as exc:
            result["fallback"] = "direct_kill"
            result["error"] = _safe_text(exc)
            try:
                process.kill()
                result["direct_kill"] = True
            except OSError:
                result["direct_kill"] = False
        return result

    def _next_sequence(self) -> int:
        with self._lock:
            self._sequence += 1
            return self._sequence

    def _append_event(self, event: dict[str, object]) -> None:
        with self._lock:
            maximum = int(self.policy["max_telemetry_events"])
            if len(self._events) < maximum:
                self._events.append(event)
            else:
                self._omitted_events += 1


def install_external_command_policy(
    policy: object,
    telemetry_path: str | os.PathLike[str] | None,
) -> ExternalCommandPolicyRuntime:
    """Install a policy in a runner process and return its runtime object."""

    return ExternalCommandPolicyRuntime(policy, telemetry_path).install()


def _shell_executable() -> str:
    if os.name != "nt":
        return "/bin/sh"
    return os.environ.get("COMSPEC") or os.path.join(
        os.environ.get("SystemRoot", r"C:\Windows"), "System32", "cmd.exe",
    )


def _native_path_resolution_supported(target: object, policy: Mapping[str, object]) -> bool:
    # Relative library names use the dynamic loader's search order, not PATH.
    # Do not claim an executable-path lookup authorizes the selected library.
    return not policy["path_allowlist"] or (
        isinstance(target, (str, bytes, os.PathLike))
        and os.path.isabs(os.fsdecode(target))
    )


def _command_provenance(
    command: object, *, cwd: object = None, env: object = None,
    search_path: bool = True,
) -> dict[str, object]:
    tokens = _command_tokens(command)
    executable = tokens[0] if tokens else "<unknown>"
    requested = os.fsdecode(executable) if isinstance(executable, (bytes, os.PathLike)) else str(executable)
    # POSIX resolves relative executables and PATH entries after chdir, using
    # the child's environment. Windows CreateProcess uses the parent's search
    # context instead. Never change the parent's cwd/environment to inspect it.
    base = Path.cwd()
    if cwd is not None and os.name != "nt":
        base = Path(os.path.abspath(os.path.join(base, os.fsdecode(cwd))))
    resolved = None
    file_descriptor = isinstance(executable, int)
    if file_descriptor:
        pass  # execve(fd, ...) selects an open file, never cwd/<fd>.
    elif os.path.dirname(requested) or not search_path:
        candidate = Path(requested)
        if not candidate.is_absolute():
            candidate = base / candidate
        if candidate.exists():
            resolved = str(candidate.resolve())
    else:
        environment = dict(env) if isinstance(env, Mapping) and os.name != "nt" else dict(os.environ)
        path_value = environment.get("PATH", environment.get(b"PATH", os.defpath))
        paths = [
            str(base / entry) if not os.path.isabs(entry) else entry
            for entry in os.fsdecode(path_value).split(os.pathsep)
        ]
        resolved = shutil.which(requested, path=os.pathsep.join(paths))
    return {
        "token_count": len(tokens),
        "argv_sha256": _json_hash([str(item) for item in tokens]),
        "requested_basename": _safe_text(_portable_basename(requested), 160),
        "requested_path_hash": _json_hash(requested),
        "resolution_status": "unsupported_file_descriptor" if file_descriptor else "resolved" if resolved else "unresolved",
        "resolved_path_sha256": _json_hash(str(Path(resolved).resolve())) if resolved else None,
        "absolute_path_retained": False,
        "_requested_basename": os.path.basename(requested),
        "_file_descriptor": file_descriptor,
        "_requested_path": requested,
        "_resolved_path": str(Path(resolved).resolve()) if resolved else None,
        "_requested_absolute_path": os.path.normpath(os.path.join(base, requested)),
    }


def _spawn_is_async(
    name: str,
    args: tuple[object, ...],
    kwargs: Mapping[str, object],
) -> bool:
    if name in {"posix_spawn", "posix_spawnp"}:
        return True
    if not name.startswith("spawn"):
        return False
    mode = args[0] if args else kwargs.get("mode")
    return mode == getattr(os, "P_NOWAIT", object())


def _public_command_provenance(provenance: Mapping[str, object]) -> dict[str, object]:
    return {
        key: value
        for key, value in provenance.items()
        if not str(key).startswith("_")
    }


def _public_event(event: Mapping[str, object]) -> dict[str, object]:
    return {
        key: value
        for key, value in event.items()
        if key not in {"started_monotonic"} and not str(key).startswith("_")
    }


def _command_tokens(command: object) -> list[object]:
    if command is None:
        return []
    if isinstance(command, (list, tuple)):
        return list(command)
    if isinstance(command, (str, bytes, os.PathLike)):
        text = os.fsdecode(command)
        try:
            # A Windows path is meaningful even when provenance is being
            # inspected by a POSIX runner.  POSIX shlex treats each
            # backslash as an escape and would turn ``C:\\dir\\tool.exe``
            # into a path-like secret string without separators.
            if os.name != "nt" and re.match(r"^(?:[A-Za-z]:[\\/]|\\\\)", text):
                return shlex.split(text, posix=False)
            return shlex.split(text, posix=os.name != "nt")
        except ValueError:
            return [text]
    return [command]


def _rule_matches(value: object, rules: object) -> bool:
    text = str(value or "")
    return any(
        fnmatch.fnmatchcase(os.path.normcase(text), os.path.normcase(str(rule)))
        for rule in rules
    )


def _path_rules_match(provenance: Mapping[str, object], rules: object) -> bool:
    # Path rules never degrade to basename rules (use command_allowlist for
    # that). Prefer the resolved target, so a trusted-looking symlink cannot
    # authorize an executable outside the selected directory. Unresolved
    # paths still permit the normal launcher to report a missing-file error.
    # CreateProcess has an application/system search order different from
    # shutil.which. Restrictive Windows path policies require an absolute
    # executable rather than guessing that order for a relative request.
    if os.name == "nt" and not os.path.isabs(str(provenance.get("_requested_path", ""))):
        return False
    path = provenance.get("_resolved_path") or provenance.get("_requested_absolute_path") or provenance.get("_requested_path")
    if not path:
        return False
    for rule in rules:
        text = os.path.normcase(str(path))
        pattern = os.path.normcase(str(rule))
        if fnmatch.fnmatchcase(text, pattern):
            return True
    return False


def _process_tree_snapshot(root_pid: int) -> dict[str, object]:
    if os.name != "posix":
        return {
            "observed": False,
            "method": "unsupported_platform_process_table",
            "root_pid": root_pid,
            "descendant_count": None,
        }
    parent_map: dict[int, int] = {}
    try:
        for item in Path("/proc").iterdir():
            if not item.name.isdigit():
                continue
            try:
                stat = (item / "stat").read_text(encoding="ascii")
                # The comm field is parenthesized and may itself contain
                # spaces; splitting the whole line misidentifies ppid.
                closing = stat.rfind(")")
                fields = stat[closing + 2 :].split()
                parent_map[int(item.name)] = int(fields[1])
            except (OSError, ValueError, IndexError):
                continue
    except OSError:
        return {
            "observed": False,
            "method": "procfs_unavailable",
            "root_pid": root_pid,
            "descendant_count": None,
        }
    descendants: set[int] = set()
    frontier = [root_pid]
    while frontier:
        parent = frontier.pop()
        children = [pid for pid, ppid in parent_map.items() if ppid == parent]
        for child in children:
            if child not in descendants:
                descendants.add(child)
                frontier.append(child)
    return {
        "observed": True,
        "method": "procfs_parent_pid_snapshot",
        "root_pid": root_pid,
        "descendant_count": len(descendants),
        "descendant_pids": sorted(descendants)[:_MAX_TREE_PIDS],
        "descendant_pids_omitted": max(0, len(descendants) - _MAX_TREE_PIDS),
    }
