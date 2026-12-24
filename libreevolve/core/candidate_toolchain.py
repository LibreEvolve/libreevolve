"""Typed toolchain and dependency-lock contract for candidate builds.

A candidate build declaration (``libreevolve.candidate_build_inputs.v1``)
records what a problem author requires of a candidate workspace before it is
built: the declared language, the toolchain that may be selected, and the exact
bytes of dependency lock files.  This module parses that declaration into
frozen dataclasses, verifies lock files against materialized workspace bytes,
validates the structure of ``toolchain.lock`` files, and can optionally probe
the declared toolchain to record its identity.

The contract is deliberately narrower than a build runner.  It never compiles
or executes candidate code; the optional probe only runs the declared version
command of a resolved toolchain executable.  A local subprocess is not a
security sandbox, and a matching identity record is evidence about one host at
one time, not a reproducibility guarantee.  Records keep basenames and hashes
only, never absolute host paths.

Run ``python -m libreevolve.core.candidate_toolchain WORKSPACE SPEC.json`` to
verify a workspace from the command line.
"""

from __future__ import annotations

import argparse
from dataclasses import dataclass
import hashlib
import json
import os
from pathlib import Path, PurePath
import re
import shutil
import stat
import subprocess
import sys
from collections.abc import Callable, Mapping, Sequence

from libreevolve.core.candidate import normalize_candidate_path
from libreevolve.core.jsonl import StrictJsonlError, load_strict_json_object
from libreevolve.core.path_utils import is_path_link
from libreevolve.core.sandbox_oci import (
    OciImageReferenceError,
    validate_image_reference,
)


CANDIDATE_BUILD_INPUTS_SCHEMA = "libreevolve.candidate_build_inputs.v1"
VERIFICATION_SCHEMA = "libreevolve.candidate_build_inputs_verification.v1"
C_TOOLCHAIN_LOCK_SCHEMA = "libreevolve.c_toolchain_lock.v1"
OCI_IMAGE_LOCK_SCHEMA = "libreevolve.oci_image_lock.v1"
TOOLCHAIN_PLACEHOLDER = "{toolchain}"
VERSION_OUTPUT_NORMALIZATION = "decoded_text_newlines_lf_then_strict_json_v1"
DEFAULT_PROBE_TIMEOUT_SEC = 10.0

MAX_LOCK_FILE_BYTES = 1024 * 1024
MAX_TOOLCHAIN_CANDIDATES = 16
MAX_VERSION_COMMAND_ARGS = 32
MAX_DEPENDENCY_LOCKS = 64
_MAX_TEXT_CHARS = 256
_HASH_CHUNK_BYTES = 1024 * 1024

_SHA256_RE = re.compile(r"[0-9a-f]{64}")
_IDENTIFIER_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.+-]{0,63}")
_TOOLCHAIN_NAME_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.+-]{0,63}")
_LOCK_KEY_RE = re.compile(r"[a-z][a-z0-9_]{0,63}")
_DATE_RE = re.compile(r"\d{4}-\d{2}-\d{2}")

_C_LANGUAGE_STANDARDS = frozenset({"c89", "c99", "c11", "c17", "c23"})
_C_OPTIMIZATIONS = frozenset({"-O0", "-O1", "-O2", "-O3", "-Os"})

_LOCK_KEYS: dict[str, frozenset[str]] = {
    C_TOOLCHAIN_LOCK_SCHEMA: frozenset(
        {
            "language_standard",
            "optimization",
            "source",
            "output",
            "external_dependencies",
        }
    ),
    OCI_IMAGE_LOCK_SCHEMA: frozenset(
        {"image", "image_version", "manifest_source", "manifest_checked_at"}
    ),
}

_TOP_LEVEL_KEYS = frozenset(
    {"schema", "language", "toolchain", "dependency_lock_sha256", "toolchain_lock"}
)
_TOOLCHAIN_KEYS = frozenset(
    {"candidates", "version_command", "executable_sha256", "version_output_sha256"}
)

# Lock-record statuses.  Only ``match`` is a passing state.
LOCK_MATCH = "match"
LOCK_MISMATCH = "mismatch"
LOCK_MISSING = "missing"
LOCK_LINK = "link_rejected"
LOCK_NOT_REGULAR = "not_regular_file"
LOCK_TOO_LARGE = "too_large"
LOCK_READ_ERROR = "read_error"


class BuildInputsError(ValueError):
    """Raised when a build declaration or a toolchain lock is malformed."""


@dataclass(frozen=True)
class LanguageDeclaration:
    """A producer's claim about the candidate language; not detection."""

    family: str
    version: str

    def to_dict(self) -> dict[str, str]:
        return {"family": self.family, "version": self.version}


@dataclass(frozen=True)
class ToolchainSpec:
    """Declared toolchain selection and optional identity pins."""

    candidates: tuple[str, ...]
    version_command: tuple[str, ...]
    executable_sha256: str | None = None
    version_output_sha256: str | None = None

    @property
    def pin_enforcement_configured(self) -> bool:
        return (
            self.executable_sha256 is not None
            and self.version_output_sha256 is not None
        )

    def to_dict(self) -> dict[str, object]:
        return {
            "candidates": list(self.candidates),
            "version_command": list(self.version_command),
            "executable_sha256": self.executable_sha256,
            "version_output_sha256": self.version_output_sha256,
        }


@dataclass(frozen=True)
class CandidateBuildInputs:
    """A validated ``libreevolve.candidate_build_inputs.v1`` declaration."""

    language: LanguageDeclaration
    dependency_lock_sha256: tuple[tuple[str, str], ...]
    toolchain: ToolchainSpec | None = None
    toolchain_lock: str | None = None

    def to_dict(self) -> dict[str, object]:
        return {
            "schema": CANDIDATE_BUILD_INPUTS_SCHEMA,
            "language": self.language.to_dict(),
            "toolchain": None if self.toolchain is None else self.toolchain.to_dict(),
            "dependency_lock_sha256": dict(self.dependency_lock_sha256),
            "toolchain_lock": self.toolchain_lock,
        }


@dataclass(frozen=True)
class ToolchainLock:
    """A parsed and schema-validated ``toolchain.lock`` file."""

    schema: str
    entries: tuple[tuple[str, str], ...]

    def get(self, key: str) -> str | None:
        return dict(self.entries).get(key)

    def to_dict(self) -> dict[str, str]:
        return {"schema": self.schema, **dict(self.entries)}


@dataclass(frozen=True)
class DependencyLockRecord:
    path: str
    expected_sha256: str
    actual_sha256: str | None
    status: str

    @property
    def matches(self) -> bool:
        return self.status == LOCK_MATCH

    def to_dict(self) -> dict[str, object]:
        return {
            "path": self.path,
            "expected_sha256": self.expected_sha256,
            "actual_sha256": self.actual_sha256,
            "status": self.status,
            "matches_expected": self.matches,
        }


@dataclass(frozen=True)
class ToolchainProbe:
    """Identity observed for the first resolvable declared toolchain."""

    selection_status: str
    selected_candidate_index: int | None = None
    selected_candidate_basename: str | None = None
    executable_sha256: str | None = None
    returncode: int | None = None
    version_output_sha256: str | None = None
    executable_pin_match: bool | None = None
    version_output_pin_match: bool | None = None
    error: str | None = None

    @property
    def ok(self) -> bool:
        return (
            self.selection_status == "resolved"
            and self.error is None
            and self.returncode == 0
            and self.executable_pin_match is not False
            and self.version_output_pin_match is not False
        )

    def to_dict(self) -> dict[str, object]:
        return {
            "selection_policy": "first_resolvable_declared_candidate",
            "selection_status": self.selection_status,
            "selected_candidate_index": self.selected_candidate_index,
            "selected_candidate_basename": self.selected_candidate_basename,
            "executable_sha256": self.executable_sha256,
            "returncode": self.returncode,
            "version_output_normalization": VERSION_OUTPUT_NORMALIZATION,
            "version_output_sha256": self.version_output_sha256,
            "executable_pin_match": self.executable_pin_match,
            "version_output_pin_match": self.version_output_pin_match,
            "error": self.error,
            "ok": self.ok,
        }


@dataclass(frozen=True)
class BuildInputsVerification:
    inputs: CandidateBuildInputs
    dependency_locks: tuple[DependencyLockRecord, ...]
    toolchain_lock: ToolchainLock | None = None
    toolchain_lock_error: str | None = None
    probe: ToolchainProbe | None = None

    @property
    def dependency_locks_match(self) -> bool:
        return all(record.matches for record in self.dependency_locks)

    @property
    def ok(self) -> bool:
        return (
            self.dependency_locks_match
            and self.toolchain_lock_error is None
            and (self.probe is None or self.probe.ok)
        )

    def to_dict(self) -> dict[str, object]:
        return {
            "schema": VERIFICATION_SCHEMA,
            "inputs": self.inputs.to_dict(),
            "dependency_lock_hash_scope": "materialized_candidate_file_bytes",
            "dependency_lock_count": len(self.dependency_locks),
            "dependency_locks": [r.to_dict() for r in self.dependency_locks],
            "dependency_locks_match": self.dependency_locks_match,
            "toolchain_lock": (
                None if self.toolchain_lock is None else self.toolchain_lock.to_dict()
            ),
            "toolchain_lock_error": self.toolchain_lock_error,
            "toolchain_probe": None if self.probe is None else self.probe.to_dict(),
            "replay_scope": "same_host_or_preprovisioned_matching_toolchain_only",
            "ok": self.ok,
        }


# --------------------------------------------------------------------------
# Declaration parsing


def parse_candidate_build_inputs(value: object) -> CandidateBuildInputs:
    """Validate a decoded JSON declaration and return its typed form."""

    if not isinstance(value, Mapping):
        raise BuildInputsError("build inputs must be a JSON object")
    unknown = sorted(set(value) - _TOP_LEVEL_KEYS)
    if unknown:
        raise BuildInputsError(f"build inputs have unsupported fields {unknown}")
    if value.get("schema") != CANDIDATE_BUILD_INPUTS_SCHEMA:
        raise BuildInputsError(
            f"schema must be {CANDIDATE_BUILD_INPUTS_SCHEMA!r}"
        )
    language = _parse_language(value.get("language"))
    toolchain = (
        None
        if value.get("toolchain") is None
        else _parse_toolchain(value["toolchain"])
    )
    pins = _parse_dependency_lock_sha256(value.get("dependency_lock_sha256", {}))
    toolchain_lock = value.get("toolchain_lock")
    if toolchain_lock is not None:
        toolchain_lock = _candidate_path("toolchain_lock", toolchain_lock)
        if toolchain_lock not in dict(pins):
            raise BuildInputsError(
                "toolchain_lock must also be pinned in dependency_lock_sha256"
            )
    if toolchain is None and not pins:
        raise BuildInputsError(
            "build inputs must declare a toolchain or at least one dependency lock"
        )
    return CandidateBuildInputs(
        language=language,
        toolchain=toolchain,
        dependency_lock_sha256=pins,
        toolchain_lock=toolchain_lock,
    )


def _parse_language(value: object) -> LanguageDeclaration:
    if not isinstance(value, Mapping) or set(value) != {"family", "version"}:
        raise BuildInputsError("language must contain exactly family and version")
    return LanguageDeclaration(
        family=_identifier("language.family", value["family"]),
        version=_identifier("language.version", value["version"]),
    )


def _parse_toolchain(value: object) -> ToolchainSpec:
    if not isinstance(value, Mapping):
        raise BuildInputsError("toolchain must be an object")
    unknown = sorted(set(value) - _TOOLCHAIN_KEYS)
    if unknown:
        raise BuildInputsError(f"toolchain has unsupported fields {unknown}")
    raw_candidates = value.get("candidates")
    if (
        not isinstance(raw_candidates, list)
        or not raw_candidates
        or len(raw_candidates) > MAX_TOOLCHAIN_CANDIDATES
    ):
        raise BuildInputsError(
            "toolchain.candidates must be a nonempty list of at most "
            f"{MAX_TOOLCHAIN_CANDIDATES} executable names"
        )
    candidates: list[str] = []
    for index, candidate in enumerate(raw_candidates):
        label = f"toolchain.candidates[{index}]"
        if not isinstance(candidate, str) or not _TOOLCHAIN_NAME_RE.fullmatch(candidate):
            raise BuildInputsError(
                f"{label} must be a bare executable name without path separators"
            )
        if candidate in candidates:
            raise BuildInputsError(f"{label} duplicates an earlier candidate")
        candidates.append(candidate)
    raw_command = value.get("version_command", [TOOLCHAIN_PLACEHOLDER, "--version"])
    if (
        not isinstance(raw_command, list)
        or not raw_command
        or len(raw_command) > MAX_VERSION_COMMAND_ARGS
        or raw_command[0] != TOOLCHAIN_PLACEHOLDER
    ):
        raise BuildInputsError(
            "toolchain.version_command must be a list beginning with "
            f"{TOOLCHAIN_PLACEHOLDER!r}"
        )
    for index, arg in enumerate(raw_command[1:], start=1):
        if (
            not isinstance(arg, str)
            or not arg
            or len(arg) > _MAX_TEXT_CHARS
            or "\x00" in arg
            or TOOLCHAIN_PLACEHOLDER in arg
        ):
            raise BuildInputsError(
                f"toolchain.version_command[{index}] must be a nonempty literal argument"
            )
    return ToolchainSpec(
        candidates=tuple(candidates),
        version_command=tuple(raw_command),
        executable_sha256=_optional_sha256(
            "toolchain.executable_sha256", value.get("executable_sha256")
        ),
        version_output_sha256=_optional_sha256(
            "toolchain.version_output_sha256", value.get("version_output_sha256")
        ),
    )


def _parse_dependency_lock_sha256(value: object) -> tuple[tuple[str, str], ...]:
    if not isinstance(value, Mapping):
        raise BuildInputsError(
            "dependency_lock_sha256 must map candidate paths to sha256 digests"
        )
    if len(value) > MAX_DEPENDENCY_LOCKS:
        raise BuildInputsError(
            f"dependency_lock_sha256 must pin at most {MAX_DEPENDENCY_LOCKS} files"
        )
    normalized: dict[str, str] = {}
    for raw_path, digest in value.items():
        path = _candidate_path("dependency_lock_sha256 key", raw_path)
        if path in normalized:
            raise BuildInputsError(
                "dependency_lock_sha256 contains duplicate normalized paths"
            )
        normalized[path] = _sha256(f"dependency_lock_sha256[{path!r}]", digest)
    return tuple(sorted(normalized.items()))


def _candidate_path(label: str, value: object) -> str:
    if not isinstance(value, str):
        raise BuildInputsError(f"{label} must be a relative candidate path")
    try:
        return normalize_candidate_path(value)
    except ValueError as exc:
        raise BuildInputsError(f"{label} is not a safe candidate path") from exc


def _identifier(label: str, value: object) -> str:
    if not isinstance(value, str) or not _IDENTIFIER_RE.fullmatch(value):
        raise BuildInputsError(
            f"{label} must be a nonempty identifier of letters, digits, '_', '.', '+' or '-'"
        )
    return value


def _sha256(label: str, value: object) -> str:
    if not isinstance(value, str) or not _SHA256_RE.fullmatch(value):
        raise BuildInputsError(f"{label} must be 64 lowercase hexadecimal characters")
    return value


def _optional_sha256(label: str, value: object) -> str | None:
    return None if value is None else _sha256(label, value)


# --------------------------------------------------------------------------
# toolchain.lock parsing


def parse_toolchain_lock(text: str) -> ToolchainLock:
    """Parse ``key=value`` lock text and validate it against its schema.

    Blank lines and lines starting with ``#`` are ignored.  The first entry
    must be ``schema=``; every schema key is required exactly once and unknown
    keys are rejected so a lock cannot silently carry unchecked meaning.
    """

    if not isinstance(text, str):
        raise BuildInputsError("toolchain lock must be text")
    entries: dict[str, str] = {}
    for line_number, raw_line in enumerate(text.splitlines(), start=1):
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        key, separator, item = line.partition("=")
        key = key.strip()
        item = item.strip()
        if not separator or not _LOCK_KEY_RE.fullmatch(key):
            raise BuildInputsError(
                f"toolchain lock line {line_number} must be key=value"
            )
        if not item or len(item) > _MAX_TEXT_CHARS or any(
            ch.isspace() for ch in item
        ):
            raise BuildInputsError(
                f"toolchain lock {key} must be a nonempty value without whitespace"
            )
        if key in entries:
            raise BuildInputsError(f"toolchain lock repeats key {key!r}")
        if not entries and key != "schema":
            raise BuildInputsError("toolchain lock must begin with schema=")
        entries[key] = item
    schema = entries.pop("schema", None)
    if schema not in _LOCK_KEYS:
        raise BuildInputsError(
            f"toolchain lock schema must be one of {sorted(_LOCK_KEYS)}"
        )
    expected = _LOCK_KEYS[schema]
    missing = sorted(expected - set(entries))
    unknown = sorted(set(entries) - expected)
    if missing or unknown:
        raise BuildInputsError(
            f"toolchain lock {schema} missing={missing} unsupported={unknown}"
        )
    if schema == C_TOOLCHAIN_LOCK_SCHEMA:
        _validate_c_lock(entries)
    else:
        _validate_oci_lock(entries)
    return ToolchainLock(schema=schema, entries=tuple(sorted(entries.items())))


def _validate_c_lock(entries: Mapping[str, str]) -> None:
    if entries["language_standard"] not in _C_LANGUAGE_STANDARDS:
        raise BuildInputsError(
            f"language_standard must be one of {sorted(_C_LANGUAGE_STANDARDS)}"
        )
    if entries["optimization"] not in _C_OPTIMIZATIONS:
        raise BuildInputsError(
            f"optimization must be one of {sorted(_C_OPTIMIZATIONS)}"
        )
    source = _candidate_path("source", entries["source"])
    output = _candidate_path("output", entries["output"])
    if source == output:
        raise BuildInputsError("source and output must differ")
    if entries["external_dependencies"] != "none":
        raise BuildInputsError("external_dependencies must be 'none'")


def _validate_oci_lock(entries: Mapping[str, str]) -> None:
    try:
        validate_image_reference(entries["image"], strict_image_digest=True)
    except OciImageReferenceError as exc:
        raise BuildInputsError(f"image must be digest pinned: {exc}") from exc
    _identifier("image_version", entries["image_version"])
    _identifier("manifest_source", entries["manifest_source"])
    if not _DATE_RE.fullmatch(entries["manifest_checked_at"]):
        raise BuildInputsError("manifest_checked_at must be YYYY-MM-DD")


def check_lock_matches_language(
    lock: ToolchainLock, language: LanguageDeclaration
) -> None:
    """Reject a lock whose own claims contradict the declared language."""

    if lock.schema == C_TOOLCHAIN_LOCK_SCHEMA:
        if language.family != "c":
            raise BuildInputsError(
                f"{C_TOOLCHAIN_LOCK_SCHEMA} requires language.family 'c'"
            )
        if language.version != lock.get("language_standard"):
            raise BuildInputsError(
                "language.version must equal the lock's language_standard"
            )


# --------------------------------------------------------------------------
# Workspace verification


def _read_workspace_file(
    workspace_root: Path, relative: str
) -> tuple[str, bytes | None]:
    current = Path(workspace_root)
    parts = relative.split("/")
    for part in parts:
        current = current / part
        if is_path_link(current):
            return LOCK_LINK, None
    try:
        info = current.stat()
    except FileNotFoundError:
        return LOCK_MISSING, None
    except OSError:
        return LOCK_READ_ERROR, None
    if not stat.S_ISREG(info.st_mode):
        return LOCK_NOT_REGULAR, None
    if info.st_size > MAX_LOCK_FILE_BYTES:
        return LOCK_TOO_LARGE, None
    try:
        with current.open("rb") as handle:
            data = handle.read(MAX_LOCK_FILE_BYTES + 1)
    except OSError:
        return LOCK_READ_ERROR, None
    if len(data) > MAX_LOCK_FILE_BYTES:
        return LOCK_TOO_LARGE, None
    return LOCK_MATCH, data


def verify_dependency_locks(
    workspace_root: Path, pins: Sequence[tuple[str, str]]
) -> tuple[tuple[DependencyLockRecord, ...], dict[str, bytes]]:
    """Hash each pinned file's materialized bytes and compare with its pin.

    Returns the records and the bytes of every readable file, so callers can
    parse a lock without reading it a second time.
    """

    records: list[DependencyLockRecord] = []
    contents: dict[str, bytes] = {}
    for path, expected in pins:
        status, data = _read_workspace_file(Path(workspace_root), path)
        actual = None
        if data is not None:
            contents[path] = data
            actual = hashlib.sha256(data).hexdigest()
            status = LOCK_MATCH if actual == expected else LOCK_MISMATCH
        records.append(
            DependencyLockRecord(
                path=path, expected_sha256=expected, actual_sha256=actual, status=status
            )
        )
    return tuple(records), contents


def toolchain_version_output_sha256(stdout: str, stderr: str) -> str:
    """Hash version output after newline normalization, stable across OSes."""

    def _normalize(text: str) -> str:
        return text.replace("\r\n", "\n").replace("\r", "\n")

    payload = json.dumps(
        {"stderr": _normalize(stderr), "stdout": _normalize(stdout)},
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=True,
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _file_sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with Path(path).open("rb") as handle:
        for chunk in iter(lambda: handle.read(_HASH_CHUNK_BYTES), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _default_probe_env() -> dict[str, str]:
    env = {"PATH": os.environ.get("PATH", "")}
    if os.name == "nt":
        for key in ("SYSTEMROOT", "PATHEXT"):
            if key in os.environ:
                env[key] = os.environ[key]
    return env


Which = Callable[..., "str | None"]
RunProcess = Callable[..., "subprocess.CompletedProcess[bytes]"]


def probe_toolchain(
    spec: ToolchainSpec,
    *,
    which: Which = shutil.which,
    run: RunProcess = subprocess.run,
    env: Mapping[str, str] | None = None,
    timeout_sec: float = DEFAULT_PROBE_TIMEOUT_SEC,
) -> ToolchainProbe:
    """Resolve the first available candidate and record its identity.

    Only the declared version command runs, with ``shell=False``, a bounded
    timeout and a minimal environment.  This is not a sandbox.
    """

    if timeout_sec <= 0:
        raise BuildInputsError("timeout_sec must be positive")
    probe_env = dict(_default_probe_env() if env is None else env)
    search_path = probe_env.get("PATH")
    for index, candidate in enumerate(spec.candidates):
        resolved = which(candidate, path=search_path)
        if resolved:
            break
    else:
        return ToolchainProbe(
            selection_status="unresolved", error="candidate_toolchain_unresolved"
        )
    basename = PurePath(resolved).name
    try:
        executable_sha256 = _file_sha256(Path(resolved))
    except OSError:
        return ToolchainProbe(
            selection_status="resolved",
            selected_candidate_index=index,
            selected_candidate_basename=basename,
            error="candidate_toolchain_read_error",
        )
    executable_pin_match = (
        None
        if spec.executable_sha256 is None
        else executable_sha256 == spec.executable_sha256
    )
    command = [resolved, *spec.version_command[1:]]
    try:
        completed = run(
            command,
            capture_output=True,
            timeout=timeout_sec,
            env=probe_env,
            shell=False,
            check=False,
        )
    except subprocess.TimeoutExpired:
        return ToolchainProbe(
            selection_status="resolved",
            selected_candidate_index=index,
            selected_candidate_basename=basename,
            executable_sha256=executable_sha256,
            executable_pin_match=executable_pin_match,
            error="candidate_toolchain_probe_timeout",
        )
    except OSError:
        return ToolchainProbe(
            selection_status="resolved",
            selected_candidate_index=index,
            selected_candidate_basename=basename,
            executable_sha256=executable_sha256,
            executable_pin_match=executable_pin_match,
            error="candidate_toolchain_probe_spawn_error",
        )
    stdout = _decode(completed.stdout)
    stderr = _decode(completed.stderr)
    version_sha256 = toolchain_version_output_sha256(stdout, stderr)
    returncode = completed.returncode
    return ToolchainProbe(
        selection_status="resolved",
        selected_candidate_index=index,
        selected_candidate_basename=basename,
        executable_sha256=executable_sha256,
        returncode=returncode,
        version_output_sha256=version_sha256,
        executable_pin_match=executable_pin_match,
        version_output_pin_match=(
            None
            if spec.version_output_sha256 is None
            else version_sha256 == spec.version_output_sha256
        ),
        error=None if returncode == 0 else "candidate_toolchain_probe_failed",
    )


def _decode(value: object) -> str:
    if isinstance(value, bytes):
        return value.decode("utf-8", errors="replace")
    return "" if value is None else str(value)


def verify_candidate_build_inputs(
    workspace_root: Path,
    inputs: CandidateBuildInputs,
    *,
    probe: bool = False,
    which: Which = shutil.which,
    run: RunProcess = subprocess.run,
    env: Mapping[str, str] | None = None,
    timeout_sec: float = DEFAULT_PROBE_TIMEOUT_SEC,
) -> BuildInputsVerification:
    """Verify a materialized candidate workspace against its declaration."""

    root = Path(workspace_root)
    if not root.is_dir() or is_path_link(root):
        raise BuildInputsError("workspace root must be an existing, non-link directory")
    records, contents = verify_dependency_locks(root, inputs.dependency_lock_sha256)
    lock: ToolchainLock | None = None
    lock_error: str | None = None
    if inputs.toolchain_lock is not None:
        status = next(r for r in records if r.path == inputs.toolchain_lock)
        if not status.matches:
            lock_error = f"toolchain lock bytes not verified: {status.status}"
        else:
            try:
                text = contents[inputs.toolchain_lock].decode("utf-8")
                lock = parse_toolchain_lock(text)
                check_lock_matches_language(lock, inputs.language)
            except UnicodeDecodeError:
                lock, lock_error = None, "toolchain lock is not UTF-8 text"
            except BuildInputsError as exc:
                lock, lock_error = None, str(exc)
    toolchain_probe = None
    if probe:
        if inputs.toolchain is None:
            raise BuildInputsError("probe requested but no toolchain is declared")
        toolchain_probe = probe_toolchain(
            inputs.toolchain, which=which, run=run, env=env, timeout_sec=timeout_sec
        )
    return BuildInputsVerification(
        inputs=inputs,
        dependency_locks=records,
        toolchain_lock=lock,
        toolchain_lock_error=lock_error,
        probe=toolchain_probe,
    )


def load_candidate_build_inputs(path: Path) -> CandidateBuildInputs:
    """Read a strict JSON declaration file (duplicate names are rejected)."""

    try:
        value = load_strict_json_object(Path(path), source="build inputs")
    except StrictJsonlError as exc:
        raise BuildInputsError(str(exc)) from exc
    return parse_candidate_build_inputs(value)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m libreevolve.core.candidate_toolchain",
        description=(
            "Verify a candidate workspace against a "
            f"{CANDIDATE_BUILD_INPUTS_SCHEMA} declaration. Exit 0 when every "
            "check passes, 1 when verification fails, 2 for an invalid declaration."
        ),
    )
    parser.add_argument("workspace", type=Path)
    parser.add_argument("spec", type=Path)
    parser.add_argument(
        "--probe-toolchain",
        action="store_true",
        help="Run the declared version command of the first resolvable toolchain.",
    )
    parser.add_argument(
        "--timeout-sec", type=float, default=DEFAULT_PROBE_TIMEOUT_SEC
    )
    args = parser.parse_args(argv)
    try:
        inputs = load_candidate_build_inputs(args.spec)
        result = verify_candidate_build_inputs(
            args.workspace,
            inputs,
            probe=args.probe_toolchain,
            timeout_sec=args.timeout_sec,
        )
    except BuildInputsError as exc:
        print(json.dumps({"ok": False, "error": str(exc)}), file=sys.stderr)
        return 2
    print(json.dumps(result.to_dict(), indent=2, sort_keys=True))
    return 0 if result.ok else 1


if __name__ == "__main__":  # pragma: no cover - exercised through main()
    raise SystemExit(main())
