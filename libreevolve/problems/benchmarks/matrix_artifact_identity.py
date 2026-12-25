"""Identity helpers for matrix publication artifacts (#829).

Ported from ``libreevolve-experimental``
(``libreevolve/problems/benchmarks/matrix_artifact_identity.py``) and adapted
to ``main``: path shape checks reuse :mod:`._path_policy`, canonical JSON
reuses :mod:`._evidence`, and the companion-notebook source-rights validator of
the experimental tree is replaced by the small offline
:func:`validate_artifact_source_rights` below.

An artifact declaration names one concrete file under an artifact root::

    {"kind": "algorithm", "path": "matrix/mm_2x2x2/algorithm.json",
     "sha256": "<64 hex>", "bytes": 123, "digest_policy": "lf_normalized",
     "source_rights": {"origin": "libreevolve_generated",
                       "license": "Apache-2.0", "redistributable": true}}

``digest_policy`` is ``"raw"`` (hash the bytes exactly) or
``"lf_normalized"`` (replace ``\\r\\n`` with ``\\n`` before hashing and
counting, so a Git ``autocrlf`` checkout on Windows still verifies). It
defaults to ``"raw"``.

Honesty boundary: these helpers only compare declared identities with files on
disk. A ``verified`` record means the file exists under the root and its digest
and size match the declaration. It says nothing about what the file claims.
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any, Callable, Iterable

from ._evidence import SHA256_RE, canonical_json
from ._path_policy import safe_relative_path

DIGEST_POLICIES = ("raw", "lf_normalized")
SOURCE_RIGHTS_ORIGINS = (
    "libreevolve_generated",
    "public_domain_construction",
    "third_party_redistributable",
)
INVENTORY_STATUSES = (
    "verified",
    "invalid_artifact",
    "unsafe_path",
    "missing_file",
    "read_error",
    "hash_mismatch",
    "bytes_mismatch",
)
_LICENSE_CHARS = frozenset(
    "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789.-+"
)

SourceRightsValidator = Callable[[dict[str, Any]], Iterable[str]]


def canonical_json_bytes(payload: object) -> bytes:
    """Deterministic, newline-terminated, indented JSON bytes.

    Raises ``ValueError`` for NaN or infinity, so no non-finite float can be
    pinned by digest.
    """

    text = json.dumps(payload, sort_keys=True, indent=2, allow_nan=False)
    return text.encode("utf-8") + b"\n"


def write_canonical_json(path: Path, payload: object) -> tuple[str, int]:
    """Write :func:`canonical_json_bytes` to ``path``; return ``(sha256, bytes)``."""

    raw = canonical_json_bytes(payload)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(raw)
    return hashlib.sha256(raw).hexdigest(), len(raw)


def identity_bytes(raw: bytes, digest_policy: str = "raw") -> bytes:
    """Bytes that a digest is computed over under ``digest_policy``."""

    if digest_policy == "lf_normalized":
        return raw.replace(b"\r\n", b"\n")
    if digest_policy == "raw":
        return raw
    raise ValueError(f"unknown digest_policy {digest_policy!r}")


def digest_and_size(raw: bytes, digest_policy: str = "raw") -> tuple[str, int]:
    """Return ``(sha256 hex, byte count)`` of ``raw`` under ``digest_policy``."""

    data = identity_bytes(raw, digest_policy)
    return hashlib.sha256(data).hexdigest(), len(data)


def file_digest_and_size(path: Path, digest_policy: str = "raw") -> tuple[str, int]:
    """Return a file's identity, or ``("", 0)`` when it cannot be read."""

    try:
        raw = path.read_bytes()
    except OSError:
        return "", 0
    return digest_and_size(raw, digest_policy)


def stable_json_sha256(value: object) -> str:
    """SHA-256 of compact, key-sorted JSON (``allow_nan=False``)."""

    return hashlib.sha256(canonical_json(value).encode("utf-8")).hexdigest()


def safe_relative_artifact_path(value: object) -> Path | None:
    """Relative path accepted under both POSIX and Windows grammar, else ``None``."""

    return safe_relative_path(value)


def resolve_under_root(root: Path, relative: object) -> tuple[Path | None, str | None]:
    """Resolve ``relative`` under ``root``; return ``(path, None)`` or ``(None, code)``.

    Codes: ``invalid_artifact_path`` (unsafe shape or unresolvable),
    ``artifact_path_outside_root`` (escapes after resolution, for example
    through a symbolic link), ``missing_artifact_file`` and
    ``artifact_path_not_file``.
    """

    safe = safe_relative_artifact_path(relative)
    if safe is None:
        return None, "invalid_artifact_path"
    try:
        base = root.resolve()
        candidate = (base / Path(*safe.parts)).resolve(strict=False)
    except (OSError, RuntimeError):
        return None, "invalid_artifact_path"
    try:
        candidate.relative_to(base)
    except ValueError:
        return None, "artifact_path_outside_root"
    if not candidate.exists():
        return None, "missing_artifact_file"
    if not candidate.is_file():
        return None, "artifact_path_not_file"
    return candidate, None


def validate_artifact_source_rights(rights: dict[str, Any]) -> list[str]:
    """Return issue codes for an artifact ``source_rights`` object.

    Required: ``origin`` in :data:`SOURCE_RIGHTS_ORIGINS`, a ``license``
    identifier (SPDX-style characters only) and ``redistributable: true``.
    ``third_party_redistributable`` also needs a non-empty ``attribution``.
    """

    issues: list[str] = []
    origin = rights.get("origin")
    if origin not in SOURCE_RIGHTS_ORIGINS:
        issues.append("invalid_origin")
    license_id = rights.get("license")
    if (
        not isinstance(license_id, str)
        or not license_id
        or len(license_id) > 64
        or any(char not in _LICENSE_CHARS for char in license_id)
    ):
        issues.append("invalid_license")
    if rights.get("redistributable") is not True:
        issues.append("not_redistributable")
    if origin == "third_party_redistributable":
        attribution = rights.get("attribution")
        if not isinstance(attribution, str) or not attribution.strip():
            issues.append("missing_attribution")
    return issues


def _is_sha256(value: object) -> bool:
    return isinstance(value, str) and SHA256_RE.fullmatch(value) is not None


def _positive_int(value: object) -> bool:
    return type(value) is int and value > 0


def matrix_artifact_inventory_record(
    artifact: object,
    root: Path,
    *,
    validate_source_rights: SourceRightsValidator = validate_artifact_source_rights,
) -> dict[str, Any]:
    """Build one concrete-file identity record for a declared artifact.

    The record's ``status`` is one of :data:`INVENTORY_STATUSES`. Every
    declaration problem is listed in ``issues``; the status names the first
    blocking one.
    """

    if not isinstance(artifact, dict):
        return {
            "kind": "unknown",
            "path": "",
            "status": "invalid_artifact",
            "issues": ["invalid_artifact"],
        }
    kind = artifact.get("kind")
    path = artifact.get("path")
    expected_sha = artifact.get("sha256")
    expected_bytes = artifact.get("bytes")
    rights = artifact.get("source_rights")
    policy = artifact.get("digest_policy", "raw")
    record: dict[str, Any] = {
        "kind": kind if isinstance(kind, str) else "unknown",
        "path": path if isinstance(path, str) else "",
        "digest_policy": policy if policy in DIGEST_POLICIES else "invalid",
        "expected_sha256": expected_sha if isinstance(expected_sha, str) else "",
        "expected_bytes": expected_bytes if _positive_int(expected_bytes) else None,
        "source_rights": rights if isinstance(rights, dict) else None,
        "status": "verified",
        "issues": [],
    }
    issues: list[str] = record["issues"]
    if policy not in DIGEST_POLICIES:
        record["status"] = "invalid_artifact"
        issues.append("invalid_digest_policy")
    if not isinstance(rights, dict):
        record["status"] = "invalid_artifact"
        issues.append("source_rights_missing")
    else:
        rights_issues = [f"source_rights_{code}" for code in validate_source_rights(rights)]
        if rights_issues:
            record["status"] = "invalid_artifact"
            issues.extend(rights_issues)
    resolved, path_issue = resolve_under_root(root, path)
    if resolved is None:
        assert path_issue is not None
        record["status"] = "missing_file" if path_issue == "missing_artifact_file" else "unsafe_path"
        issues.append(path_issue)
        return record
    try:
        raw = resolved.read_bytes()
    except OSError:
        record["status"] = "read_error"
        issues.append("artifact_read_error")
        return record
    actual_sha, actual_bytes = digest_and_size(
        raw, policy if policy in DIGEST_POLICIES else "raw"
    )
    record["actual_sha256"] = actual_sha
    record["actual_bytes"] = actual_bytes
    if not _is_sha256(expected_sha):
        if record["status"] == "verified":
            record["status"] = "hash_mismatch"
        issues.append("invalid_expected_artifact_hash")
    elif actual_sha != expected_sha:
        if record["status"] == "verified":
            record["status"] = "hash_mismatch"
        issues.append("artifact_hash_mismatch")
    if not _positive_int(expected_bytes):
        if record["status"] == "verified":
            record["status"] = "bytes_mismatch"
        issues.append("invalid_expected_artifact_bytes")
    elif actual_bytes != expected_bytes:
        if record["status"] == "verified":
            record["status"] = "bytes_mismatch"
        issues.append("artifact_bytes_mismatch")
    return record


__all__ = [
    "DIGEST_POLICIES",
    "INVENTORY_STATUSES",
    "SOURCE_RIGHTS_ORIGINS",
    "SourceRightsValidator",
    "canonical_json_bytes",
    "digest_and_size",
    "file_digest_and_size",
    "identity_bytes",
    "matrix_artifact_inventory_record",
    "resolve_under_root",
    "safe_relative_artifact_path",
    "stable_json_sha256",
    "validate_artifact_source_rights",
    "write_canonical_json",
]
