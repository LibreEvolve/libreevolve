"""Stable, bounded source reads for evaluator artifact copy-out.

This module deliberately has no evaluator integration.  It provides the small
descriptor/handle boundary that an evaluator can use when it needs to retain a
file from a temporary candidate workspace:

* :func:`select_artifact_sources` performs deterministic, relative-path
  selection and records selection-time identities.
* :func:`read_selected_artifact` opens a selected path through a directory file
  descriptor or native Windows handle, reads at most ``max_bytes + 1`` bytes,
  and validates post-read identity before returning bytes for redaction/storage.
  When the caller supplies a canonical lowercase SHA-256 ``expected_sha256``,
  bytes whose digest differs are discarded with ``digest_mismatch``.

Content digests reuse :func:`libreevolve.problems.abstractions.bytes_sha256`
and :class:`~libreevolve.problems.abstractions.ArtifactIdentity`.  A verified
identity says the bytes came from the selected, unchanged file; it does not
say the content is correct or safe.  Local file identity checks are not a
security sandbox.

The returned data bytes are intentionally kept separate from JSON-safe
metadata.  Callers must use :meth:`ArtifactSourceReadResult.to_metadata` for
retained diagnostics and provenance.
"""

from __future__ import annotations

from collections.abc import Iterator, Sequence
import ctypes
from dataclasses import dataclass, field, replace
import errno
import fnmatch
import ntpath
import os
from pathlib import Path
import re
import stat as stat_module
import unicodedata
from typing import Any

from libreevolve.core.redaction import redact_sensitive_text
from libreevolve.problems.abstractions import (
    ArtifactIdentity,
    ConstructorRole,
    bytes_sha256,
)


ARTIFACT_SOURCE_IDENTITY_SCHEMA = (
    "libreevolve.evaluator_artifact_source_identity.v1"
)
ARTIFACT_SOURCE_READ_SCHEMA = "libreevolve.evaluator_artifact_source_read.v1"
ARTIFACT_SOURCE_CAPABILITIES_SCHEMA = (
    "libreevolve.evaluator_artifact_source_capabilities.v1"
)

SOURCE_STATUS_VERIFIED = "verified"
SOURCE_STATUS_SHARED_FILE = "shared_file"
SOURCE_STATUS_PLATFORM_LIMITED = "platform_limited"
SOURCE_STATUS_IDENTITY_DRIFT = "source_identity_drift"
SOURCE_STATUS_LINK_REJECTED = "link_rejected"
SOURCE_STATUS_READ_ERROR = "read_error"
SOURCE_STATUS_BUDGET_EXCEEDED = "budget_exceeded"
SOURCE_STATUS_DIGEST_MISMATCH = "digest_mismatch"

_MAX_RELATIVE_PATH_CHARS = 1_024
_MAX_SHARED_PATHS = 32
MAX_READ_BYTES = 64 * 1024 * 1024
# Windows allocates a buffer for each read, including short reads.
_READ_CHUNK_BYTES = 1024 * 1024
DEFAULT_MAX_ENTRIES = 100_000
_IDENTITY_FIELDS = (
    "device",
    "inode",
    "nlink",
    "size",
    "mtime_ns",
    "ctime_ns",
)
_SAFE_ERROR_TYPE = re.compile(r"^[A-Za-z_][A-Za-z0-9_.-]{0,79}$")

_O_CLOEXEC = int(getattr(os, "O_CLOEXEC", 0))
_O_DIRECTORY = int(getattr(os, "O_DIRECTORY", 0))
_O_NOFOLLOW = int(getattr(os, "O_NOFOLLOW", 0))
_O_NONBLOCK = int(getattr(os, "O_NONBLOCK", 0))

_WINDOWS_FILE_ATTRIBUTE_DIRECTORY = 0x10
_WINDOWS_FILE_ATTRIBUTE_REPARSE_POINT = 0x400
_WINDOWS_FILE_FLAG_BACKUP_SEMANTICS = 0x02000000
_WINDOWS_FILE_FLAG_OPEN_REPARSE_POINT = 0x00200000
_WINDOWS_GENERIC_READ = 0x80000000
_WINDOWS_FILE_READ_ATTRIBUTES = 0x80
_WINDOWS_FILE_SHARE_READ = 0x1
_WINDOWS_FILE_SHARE_WRITE = 0x2
_WINDOWS_FILE_SHARE_DELETE = 0x4
_WINDOWS_OPEN_EXISTING = 3
_WINDOWS_VOLUME_NAME_NONE = 0
_WINDOWS_INVALID_FILE_ATTRIBUTES = 0xFFFFFFFF
_WINDOWS_INVALID_HANDLE = ctypes.c_void_p(-1).value
_WINDOWS_FILETIME_EPOCH_100NS = 116444736000000000


if os.name == "nt":
    from ctypes import wintypes

    class _WindowsFileTime(ctypes.Structure):
        _fields_ = [
            ("dwLowDateTime", wintypes.DWORD),
            ("dwHighDateTime", wintypes.DWORD),
        ]

    class _WindowsByHandleFileInformation(ctypes.Structure):
        _fields_ = [
            ("dwFileAttributes", wintypes.DWORD),
            ("ftCreationTime", _WindowsFileTime),
            ("ftLastAccessTime", _WindowsFileTime),
            ("ftLastWriteTime", _WindowsFileTime),
            ("dwVolumeSerialNumber", wintypes.DWORD),
            ("nFileSizeHigh", wintypes.DWORD),
            ("nFileSizeLow", wintypes.DWORD),
            ("nNumberOfLinks", wintypes.DWORD),
            ("nFileIndexHigh", wintypes.DWORD),
            ("nFileIndexLow", wintypes.DWORD),
        ]

    _WINDOWS_KERNEL32 = ctypes.WinDLL("kernel32", use_last_error=True)
    _WINDOWS_KERNEL32.CreateFileW.argtypes = [
        wintypes.LPCWSTR,
        wintypes.DWORD,
        wintypes.DWORD,
        ctypes.c_void_p,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.HANDLE,
    ]
    _WINDOWS_KERNEL32.CreateFileW.restype = wintypes.HANDLE
    _WINDOWS_KERNEL32.CloseHandle.argtypes = [wintypes.HANDLE]
    _WINDOWS_KERNEL32.CloseHandle.restype = wintypes.BOOL
    _WINDOWS_KERNEL32.GetFileInformationByHandle.argtypes = [
        wintypes.HANDLE,
        ctypes.POINTER(_WindowsByHandleFileInformation),
    ]
    _WINDOWS_KERNEL32.GetFileInformationByHandle.restype = wintypes.BOOL
    _WINDOWS_KERNEL32.GetFileAttributesW.argtypes = [wintypes.LPCWSTR]
    _WINDOWS_KERNEL32.GetFileAttributesW.restype = wintypes.DWORD
    _WINDOWS_KERNEL32.GetFinalPathNameByHandleW.argtypes = [
        wintypes.HANDLE,
        wintypes.LPWSTR,
        wintypes.DWORD,
        wintypes.DWORD,
    ]
    _WINDOWS_KERNEL32.GetFinalPathNameByHandleW.restype = wintypes.DWORD
    _WINDOWS_KERNEL32.ReadFile.argtypes = [
        wintypes.HANDLE,
        ctypes.c_void_p,
        wintypes.DWORD,
        ctypes.POINTER(wintypes.DWORD),
        ctypes.c_void_p,
    ]
    _WINDOWS_KERNEL32.ReadFile.restype = wintypes.BOOL
    _WINDOWS_HANDLE_API_AVAILABLE = True
else:
    wintypes = None
    _WINDOWS_KERNEL32 = None
    _WINDOWS_HANDLE_API_AVAILABLE = False


def _supports_open_dir_fd() -> bool:
    supported = getattr(os, "supports_dir_fd", ())
    try:
        return os.open in supported
    except TypeError:
        return False


_HAS_DIR_FD = _supports_open_dir_fd()
_HAS_NOFOLLOW = bool(_O_NOFOLLOW)
_HAS_DIRECTORY_FLAG = bool(_O_DIRECTORY)
_SECURE_RELATIVE_OPEN_AVAILABLE = (
    _HAS_DIR_FD and _HAS_NOFOLLOW and _HAS_DIRECTORY_FLAG and bool(_O_NONBLOCK)
)


def _windows_error(operation: str) -> OSError:
    code = ctypes.get_last_error() or errno.EIO
    return OSError(code, operation)


def _windows_handle_is_invalid(handle: object) -> bool:
    value = getattr(handle, "value", handle)
    return value in (None, _WINDOWS_INVALID_HANDLE)


def _windows_filetime_ns(value: object) -> int | None:
    if not isinstance(value, _WindowsFileTime):
        return None
    ticks = (int(value.dwHighDateTime) << 32) | int(value.dwLowDateTime)
    if ticks < _WINDOWS_FILETIME_EPOCH_100NS:
        return None
    return (ticks - _WINDOWS_FILETIME_EPOCH_100NS) * 100


def _windows_path_attributes(path: Path) -> int | None:
    if not _WINDOWS_HANDLE_API_AVAILABLE:
        return None
    attributes = int(_WINDOWS_KERNEL32.GetFileAttributesW(str(path)))
    if attributes == _WINDOWS_INVALID_FILE_ATTRIBUTES:
        return None
    return attributes


def _windows_path_is_reparse_point(path: Path) -> bool:
    attributes = _windows_path_attributes(path)
    return attributes is not None and bool(
        attributes & _WINDOWS_FILE_ATTRIBUTE_REPARSE_POINT
    )


def _windows_handle_identity(handle: object) -> dict[str, Any]:
    if not _WINDOWS_HANDLE_API_AVAILABLE:
        return {
            "device": None,
            "inode": None,
            "nlink": None,
            "size": None,
            "mtime_ns": None,
            "ctime_ns": None,
            "regular_file": None,
            "directory": None,
            "reparse_point": None,
        }
    information = _WindowsByHandleFileInformation()
    if not _WINDOWS_KERNEL32.GetFileInformationByHandle(
        handle,
        ctypes.byref(information),
    ):
        raise _windows_error("GetFileInformationByHandle failed")
    attributes = int(information.dwFileAttributes)
    directory = bool(attributes & _WINDOWS_FILE_ATTRIBUTE_DIRECTORY)
    reparse_point = bool(attributes & _WINDOWS_FILE_ATTRIBUTE_REPARSE_POINT)
    file_id = (int(information.nFileIndexHigh) << 32) | int(
        information.nFileIndexLow
    )
    size = (int(information.nFileSizeHigh) << 32) | int(information.nFileSizeLow)
    return {
        "device": _safe_int(
            int(information.dwVolumeSerialNumber),
            zero_is_missing=True,
        ),
        "inode": _safe_int(file_id, zero_is_missing=True),
        "nlink": _safe_int(int(information.nNumberOfLinks)),
        "size": _safe_int(size),
        "mtime_ns": _windows_filetime_ns(information.ftLastWriteTime),
        "ctime_ns": _windows_filetime_ns(information.ftCreationTime),
        "regular_file": not directory and not reparse_point,
        "directory": directory,
        "reparse_point": reparse_point,
    }


def _windows_open_path(path: Path, *, directory: bool) -> object:
    if not _WINDOWS_HANDLE_API_AVAILABLE:
        raise OSError(errno.ENOTSUP, "Windows handle API unavailable")
    flags = _WINDOWS_FILE_FLAG_OPEN_REPARSE_POINT
    if directory:
        flags |= _WINDOWS_FILE_FLAG_BACKUP_SEMANTICS
    handle = _WINDOWS_KERNEL32.CreateFileW(
        str(path),
        _WINDOWS_GENERIC_READ | _WINDOWS_FILE_READ_ATTRIBUTES,
        _WINDOWS_FILE_SHARE_READ
        | _WINDOWS_FILE_SHARE_WRITE
        | _WINDOWS_FILE_SHARE_DELETE,
        None,
        _WINDOWS_OPEN_EXISTING,
        flags,
        None,
    )
    if _windows_handle_is_invalid(handle):
        raise _windows_error("CreateFileW failed")
    return handle


def _windows_close_handle(handle: object) -> None:
    if _WINDOWS_HANDLE_API_AVAILABLE and not _windows_handle_is_invalid(handle):
        _WINDOWS_KERNEL32.CloseHandle(handle)


def _windows_final_path(handle: object) -> str:
    if not _WINDOWS_HANDLE_API_AVAILABLE:
        raise OSError(errno.ENOTSUP, "Windows handle API unavailable")
    size = 512
    while size <= 32_768:
        buffer = ctypes.create_unicode_buffer(size)
        length = int(
            _WINDOWS_KERNEL32.GetFinalPathNameByHandleW(
                handle,
                buffer,
                size,
                _WINDOWS_VOLUME_NAME_NONE,
            )
        )
        if length == 0:
            raise _windows_error("GetFinalPathNameByHandleW failed")
        if length < size:
            return buffer.value[:length]
        size *= 2
    raise OSError(errno.ENAMETOOLONG, "Windows final path is too long")


def _windows_normalize_final_path(path: str) -> str:
    value = path.replace("/", "\\")
    if value.startswith("\\\\?\\UNC\\"):
        value = "\\\\" + value[8:]
    elif value.startswith("\\\\?\\"):
        value = value[4:]
    return ntpath.normcase(ntpath.normpath(value))


def _windows_path_is_within(root_path: str, child_path: str) -> bool:
    try:
        return ntpath.commonpath([root_path, child_path]) == root_path
    except ValueError:
        return False


def _windows_read_handle(handle: object, max_bytes: int) -> bytes:
    if not _WINDOWS_HANDLE_API_AVAILABLE:
        raise OSError(errno.ENOTSUP, "Windows handle API unavailable")
    buffer = ctypes.create_string_buffer(max_bytes)
    read_count = wintypes.DWORD()
    if not _WINDOWS_KERNEL32.ReadFile(
        handle,
        ctypes.cast(buffer, ctypes.c_void_p),
        max_bytes,
        ctypes.byref(read_count),
        None,
    ):
        raise _windows_error("ReadFile failed")
    return buffer.raw[: int(read_count.value)]


def _windows_snapshot_path(path: Path, *, directory: bool) -> dict[str, Any]:
    handle = _windows_open_path(path, directory=directory)
    try:
        return _windows_handle_identity(handle)
    finally:
        _windows_close_handle(handle)


class ArtifactSourceSelectionError(ValueError):
    """Raised when the candidate root cannot be safely selected."""

    def __init__(self, reason: str, *, error: BaseException | None = None):
        super().__init__(reason)
        self.reason = reason
        self.error = error


def _safe_int(value: object, *, zero_is_missing: bool = False) -> int | None:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        return None
    if zero_is_missing and value == 0:
        return None
    return value


def _identity_snapshot(stat_result: os.stat_result) -> dict[str, Any]:
    mode = getattr(stat_result, "st_mode", None)
    regular_file = (
        stat_module.S_ISREG(mode) if isinstance(mode, int) else None
    )
    directory = stat_module.S_ISDIR(mode) if isinstance(mode, int) else None
    return {
        "device": _safe_int(getattr(stat_result, "st_dev", None), zero_is_missing=True),
        "inode": _safe_int(getattr(stat_result, "st_ino", None), zero_is_missing=True),
        "nlink": _safe_int(getattr(stat_result, "st_nlink", None)),
        "size": _safe_int(getattr(stat_result, "st_size", None)),
        "mtime_ns": _safe_int(getattr(stat_result, "st_mtime_ns", None)),
        "ctime_ns": _safe_int(getattr(stat_result, "st_ctime_ns", None)),
        "regular_file": regular_file,
        "directory": directory,
    }


def _identity_key(identity: dict[str, Any]) -> tuple[int, int] | None:
    device = identity.get("device")
    inode = identity.get("inode")
    if (
        isinstance(device, int)
        and not isinstance(device, bool)
        and isinstance(inode, int)
        and not isinstance(inode, bool)
    ):
        return device, inode
    return None


def _identity_fields_available(identity: dict[str, Any]) -> list[str]:
    return [field for field in _IDENTITY_FIELDS if identity.get(field) is not None]


def _identity_is_complete(identity: dict[str, Any]) -> bool:
    return all(identity.get(field) is not None for field in _IDENTITY_FIELDS)


def _identity_id_is_available(identity: dict[str, Any]) -> bool:
    return _identity_key(identity) is not None


def _missing_identity_fields(selection: "ArtifactSourceSelection") -> list[str]:
    missing: list[str] = [
        field
        for field in _IDENTITY_FIELDS
        if selection.selection_identity.get(field) is None
    ]
    if not _identity_id_is_available(selection.root_identity):
        missing.extend(
            field
            for field in ("root_device", "root_inode")
            if selection.root_identity.get(field.removeprefix("root_")) is None
        )
    for index, (_, identity) in enumerate(selection.ancestor_identities):
        if not _identity_id_is_available(identity):
            missing.extend(
                f"ancestor_{index}_{field}"
                for field in ("device", "inode")
                if identity.get(field) is None
            )
    return missing


def _selection_identity_is_supported(selection: "ArtifactSourceSelection") -> bool:
    return not _missing_identity_fields(selection)


def _all_checks_true(checks: dict[str, bool | None], *names: str) -> bool:
    return all(checks.get(name) is True for name in names)


def _safe_display_text(value: object, *, limit: int) -> str:
    text = redact_sensitive_text(str(value))
    output: list[str] = []
    for character in text[:limit]:
        category = unicodedata.category(character)
        if character in "\r\n\t" or category.startswith("C"):
            output.append("_")
        else:
            output.append(character)
    return "".join(output)


def _safe_relative_path(value: object) -> str:
    return _safe_display_text(value, limit=_MAX_RELATIVE_PATH_CHARS)


def _safe_error_type(error: BaseException) -> str:
    name = type(error).__name__
    return name if _SAFE_ERROR_TYPE.fullmatch(name) else "OSError"


def _safe_errno(error: BaseException) -> int | None:
    value = getattr(error, "errno", None)
    return _safe_int(value)


def _safe_error_metadata(error: BaseException) -> dict[str, Any]:
    result: dict[str, Any] = {"error_type": _safe_error_type(error)}
    number = _safe_errno(error)
    if number is not None:
        result["errno"] = number
    return result


def platform_capabilities() -> dict[str, Any]:
    """Return the bounded host capabilities used by this module.

    A false ``secure_relative_open`` means the module cannot guarantee that a
    path walk remains anchored beneath the selected root while ancestors are
    being replaced.  The read API rejects that case instead of claiming a
    verified source identity.
    """

    return {
        "schema": ARTIFACT_SOURCE_CAPABILITIES_SCHEMA,
        "secure_relative_open": bool(
            _SECURE_RELATIVE_OPEN_AVAILABLE or _WINDOWS_HANDLE_API_AVAILABLE
        ),
        "directory_fd": bool(_HAS_DIR_FD),
        "no_follow": bool(_HAS_NOFOLLOW),
        "directory_flag": bool(_HAS_DIRECTORY_FLAG),
        "nonblocking_file_open": bool(_O_NONBLOCK),
        "selection_entry_limit_policy": "reject_whole_selection_on_overflow_v1",
        "windows_handle_identity": bool(_WINDOWS_HANDLE_API_AVAILABLE),
        "windows_reparse_rejection": bool(_WINDOWS_HANDLE_API_AVAILABLE),
        "windows_handle_path_containment": bool(_WINDOWS_HANDLE_API_AVAILABLE),
        "identity_fields": list(_IDENTITY_FIELDS),
        "identity_zero_policy": "zero_device_or_inode_is_unavailable",
        "max_read_bytes": MAX_READ_BYTES,
        "default_max_entries": DEFAULT_MAX_ENTRIES,
        "content_digest": "sha256",
    }


def canonical_sha256(value: object) -> str:
    """Return ``value`` if it is a canonical lowercase SHA-256 hex digest.

    Validation is delegated to :class:`ArtifactIdentity`, so this module and
    archive identities accept exactly the same digest spelling.  Uppercase,
    prefixed, padded or truncated digests are rejected rather than normalized.
    """

    try:
        ArtifactIdentity("source", value, ConstructorRole.RAW)  # type: ignore[arg-type]
    except ValueError:
        raise ValueError(
            "expected_sha256 must be a lowercase 64-character SHA-256 hex digest"
        ) from None
    assert isinstance(value, str)
    return value


def _validate_patterns(label: str, value: object) -> list[str]:
    if not isinstance(value, Sequence) or isinstance(value, (str, bytes, bytearray)):
        raise ValueError(f"{label} must be a sequence of glob patterns")
    normalized: list[str] = []
    for item in value:
        if not isinstance(item, str) or not item or item != item.strip():
            raise ValueError(f"{label} contains an invalid glob pattern")
        if "\\" in item or item.startswith("/") or re.match(r"^[A-Za-z]:", item):
            raise ValueError(f"{label} contains an unsafe glob pattern")
        if any(unicodedata.category(character) == "Cf" for character in item):
            raise ValueError(f"{label} contains an unsafe glob pattern")
        if redact_sensitive_text(item) != item:
            raise ValueError(f"{label} contains a secret-like glob pattern")
        parts = item.split("/")
        if any(part in {"", ".", ".."} for part in parts):
            raise ValueError(f"{label} contains an unsafe glob pattern")
        normalized.append(item)
    return normalized


def _glob_matches(relative_path: str, pattern: str) -> bool:
    relative_parts = relative_path.split("/")
    pattern_parts = pattern.split("/")
    return _glob_match_segments(pattern_parts, relative_parts)


def _glob_match_segments(pattern_parts: list[str], relative_parts: list[str]) -> bool:
    # Track reachable pattern positions without recursion or backtracking.
    # A ** can match zero segments (advance) or consume one (stay put).
    reachable = {0}
    for segment in relative_parts:
        for index in range(len(pattern_parts)):
            if index in reachable and pattern_parts[index] == "**":
                reachable.add(index + 1)
        next_positions = set()
        for index in reachable:
            if index == len(pattern_parts):
                continue
            pattern = pattern_parts[index]
            if pattern == "**":
                next_positions.add(index)
            elif fnmatch.fnmatchcase(segment, pattern):
                next_positions.add(index + 1)
        reachable = next_positions
        if not reachable:
            return False
    for index in range(len(pattern_parts)):
        if index in reachable and pattern_parts[index] == "**":
            reachable.add(index + 1)
    return len(pattern_parts) in reachable


def _skip_record(
    relative_path: str,
    reason: str,
    error: BaseException | None = None,
) -> dict[str, Any]:
    record: dict[str, Any] = {
        "path": _safe_relative_path(relative_path),
        "reason": _safe_display_text(reason, limit=96),
    }
    if error is not None:
        record.update(_safe_error_metadata(error))
    return record


def _capture_ancestor_identities(
    root: Path,
    parts: tuple[str, ...],
) -> tuple[tuple[str, dict[str, Any]], ...]:
    if os.name == "nt":
        ancestors: list[tuple[str, dict[str, Any]]] = []
        for index in range(1, len(parts)):
            path = root.joinpath(*parts[:index])
            if _windows_path_is_reparse_point(path):
                raise OSError(errno.ELOOP, "ancestor reparse point")
            handle = _windows_open_path(path, directory=True)
            try:
                identity = _windows_handle_identity(handle)
            finally:
                _windows_close_handle(handle)
            if identity.get("directory") is not True:
                raise NotADirectoryError(errno.ENOTDIR, "ancestor is not a directory")
            if identity.get("reparse_point") is True:
                raise OSError(errno.ELOOP, "ancestor reparse point")
            ancestors.append((parts[index - 1], identity))
        return tuple(ancestors)
    ancestors: list[tuple[str, dict[str, Any]]] = []
    for index in range(1, len(parts)):
        path = root.joinpath(*parts[:index])
        if path.is_symlink():
            raise OSError(errno.ELOOP, "ancestor link")
        stat_result = path.stat()
        identity = _identity_snapshot(stat_result)
        if identity.get("directory") is not True:
            raise NotADirectoryError(errno.ENOTDIR, "ancestor is not a directory")
        ancestors.append((parts[index - 1], identity))
    return tuple(ancestors)


class _SelectionEntriesExceeded(Exception):
    """Internal sentinel: never publish a filesystem-order-dependent prefix."""


def _iter_candidate_paths(root: Path, max_entries: int | None) -> Iterator[Path]:
    """Enumerate at most cap + one sentinel before sorting or selecting.

    Reject the entire selection on overflow: sorting a bounded scanner prefix
    would silently make retention depend on filesystem enumeration order. An
    iterative walk also avoids recursion failure for a deeply nested tree.
    Scanners are closed before processing entries or descending into children.
    """
    pending = [root]
    paths: list[Path] = []
    while pending:
        directory = pending.pop()
        entries = []
        with os.scandir(directory) as scanner:
            for entry in scanner:
                if max_entries is not None and len(paths) >= max_entries:
                    raise _SelectionEntriesExceeded
                paths.append(Path(entry.path))
                entries.append(entry)
        for entry in entries:
            if not entry.is_dir(follow_symlinks=False):
                continue
            child = Path(entry.path)
            # Windows junctions can look like directories even without following
            # symlinks. Keep the entry in paths for skip accounting, but never scan it.
            if os.name == "nt" and _windows_path_is_reparse_point(child):
                continue
            pending.append(child)
    yield from sorted(paths, key=lambda path: path.relative_to(root).parts)


@dataclass(frozen=True)
class ArtifactSourceSelection:
    """A selected relative file and its selection-time identity.

    ``root`` and ``path`` are operational fields for the caller and are never
    emitted by :meth:`to_metadata`; only the relative path is metadata-safe.
    """

    relative_path: str
    root: Path = field(repr=False, compare=False)
    parts: tuple[str, ...] = field(repr=False, compare=False)
    selection_identity: dict[str, Any] = field(repr=False, compare=False)
    root_identity: dict[str, Any] = field(repr=False, compare=False)
    ancestor_identities: tuple[tuple[str, dict[str, Any]], ...] = field(
        repr=False,
        compare=False,
    )
    shared_file: bool = False
    shared_paths: tuple[str, ...] = ()
    shared_path_count: int = 0
    shared_paths_omitted: int = 0
    capabilities: dict[str, Any] = field(default_factory=platform_capabilities)

    @property
    def path(self) -> Path:
        return self.root.joinpath(*self.parts)

    def to_metadata(self) -> dict[str, Any]:
        return {
            "schema": ARTIFACT_SOURCE_IDENTITY_SCHEMA,
            "status": (
                SOURCE_STATUS_SHARED_FILE
                if self.shared_file
                else (
                    SOURCE_STATUS_PLATFORM_LIMITED
                    if not _identity_is_complete(self.selection_identity)
                    else "selected"
                )
            ),
            "path": _safe_relative_path(self.relative_path),
            "selection": dict(self.selection_identity),
            "available_fields": _identity_fields_available(self.selection_identity),
            "missing_identity_fields": _missing_identity_fields(self),
            "shared_file": bool(self.shared_file),
            "shared_paths": [
                _safe_relative_path(path) for path in self.shared_paths[:_MAX_SHARED_PATHS]
            ],
            "shared_path_count": int(self.shared_path_count),
            "shared_paths_omitted": int(self.shared_paths_omitted),
            "capabilities": dict(self.capabilities),
        }


def select_artifact_sources(
    candidate_root: str | os.PathLike[str],
    include: Sequence[str],
    exclude: Sequence[str] = (),
    *,
    max_files: int | None = None,
    max_entries: int | None = DEFAULT_MAX_ENTRIES,
) -> tuple[list[ArtifactSourceSelection], list[dict[str, Any]]]:
    """Select regular files beneath ``candidate_root`` with stable baselines.

    Paths are selected by relative POSIX glob patterns.  The returned
    selections retain only operational ``Path`` objects and sanitized numeric
    identity snapshots; metadata never contains an absolute source path.
    ``max_files`` is an optional deterministic selection cap.  A value of zero
    selects no files and reports matching files as ``max_files`` skips.
    ``max_entries`` bounds global enumeration before sorting (plus one overflow
    sentinel). Overflow rejects the whole selection with ``selection_entries``;
    a filesystem-order-dependent prefix is never retained. ``None`` explicitly
    disables this bound. Enumeration errors reject the whole selection with a
    sanitized ``selection_scan_error`` skip.
    """

    include_patterns = _validate_patterns("include", include)
    exclude_patterns = _validate_patterns("exclude", exclude)
    if isinstance(max_files, bool) or (
        max_files is not None
        and (not isinstance(max_files, int) or max_files < 0)
    ):
        raise ValueError("max_files must be a non-negative integer or None")
    if isinstance(max_entries, bool) or (
        max_entries is not None
        and (not isinstance(max_entries, int) or max_entries < 0)
    ):
        raise ValueError("max_entries must be a non-negative integer or None")

    raw_root = Path(candidate_root)
    try:
        root = raw_root.resolve(strict=True)
    except OSError as error:
        raise ArtifactSourceSelectionError("root_unavailable", error=error) from error
    try:
        if os.name == "nt":
            root_identity = _windows_snapshot_path(root, directory=True)
        else:
            root_identity = _identity_snapshot(root.stat())
    except OSError as error:
        raise ArtifactSourceSelectionError("root_unavailable", error=error) from error
    if root_identity.get("directory") is not True:
        raise ArtifactSourceSelectionError("root_not_directory")

    selected: list[ArtifactSourceSelection] = []
    skipped: list[dict[str, Any]] = []
    try:
        paths = list(_iter_candidate_paths(root, max_entries))
    except _SelectionEntriesExceeded:
        return [], [{
            "path": "<selection>",
            "reason": "selection_entries",
            "entries": int(max_entries),
        }]
    except OSError as error:
        # Incomplete scans cannot supply a deterministic selection prefix.
        # Discard all collected paths and do not restart the global budget.
        return [], [_skip_record("<selection>", "selection_scan_error", error)]
    for path in paths:
        try:
            relative_path = path.relative_to(root).as_posix()
        except ValueError:
            continue
        if not any(_glob_matches(relative_path, pattern) for pattern in include_patterns):
            continue
        if any(_glob_matches(relative_path, pattern) for pattern in exclude_patterns):
            continue
        attributes = _windows_path_attributes(path) if os.name == "nt" else None
        if path.is_symlink() or (
            attributes is not None and attributes & _WINDOWS_FILE_ATTRIBUTE_REPARSE_POINT
        ):
            skipped.append(_skip_record(relative_path, "link_not_followed"))
            continue
        try:
            resolved = path.resolve(strict=True)
        except OSError as error:
            skipped.append(_skip_record(relative_path, "resolve_error", error))
            continue
        if resolved != root and root not in resolved.parents:
            skipped.append(_skip_record(relative_path, "path_escape"))
            continue
        # CreateFileW without backup semantics cannot open directories as files.
        if attributes is not None and attributes & _WINDOWS_FILE_ATTRIBUTE_DIRECTORY:
            skipped.append(_skip_record(relative_path, "not_file"))
            continue
        try:
            if os.name == "nt":
                identity = _windows_snapshot_path(path, directory=False)
            else:
                identity = _identity_snapshot(path.stat())
        except OSError as error:
            skipped.append(_skip_record(relative_path, "stat_error", error))
            continue
        if identity.get("regular_file") is not True:
            skipped.append(_skip_record(relative_path, "not_file"))
            continue
        if max_files is not None and len(selected) >= max_files:
            skipped.append(_skip_record(relative_path, "max_files"))
            continue
        parts = tuple(relative_path.split("/"))
        try:
            ancestors = _capture_ancestor_identities(root, parts)
        except OSError as error:
            skipped.append(_skip_record(relative_path, "ancestor_stat_error", error))
            continue
        selected.append(
            ArtifactSourceSelection(
                relative_path=relative_path,
                root=root,
                parts=parts,
                selection_identity=identity,
                root_identity=dict(root_identity),
                ancestor_identities=ancestors,
            )
        )

    identity_groups: dict[tuple[int, int], list[str]] = {}
    for item in selected:
        key = _identity_key(item.selection_identity)
        if key is not None:
            identity_groups.setdefault(key, []).append(item.relative_path)
    updated: list[ArtifactSourceSelection] = []
    for item in selected:
        key = _identity_key(item.selection_identity)
        paths_for_identity = identity_groups.get(key, []) if key is not None else []
        nlink = item.selection_identity.get("nlink")
        shared = bool(isinstance(nlink, int) and nlink > 1) or len(paths_for_identity) > 1
        if shared and not paths_for_identity:
            paths_for_identity = [item.relative_path]
        shared_paths = (
            tuple(paths_for_identity[:_MAX_SHARED_PATHS]) if shared else ()
        )
        shared_path_count = len(paths_for_identity) if shared else 0
        updated.append(
            replace(
                item,
                shared_file=shared,
                shared_paths=shared_paths,
                shared_path_count=shared_path_count,
                shared_paths_omitted=max(0, shared_path_count - len(shared_paths)),
            )
        )
    return updated, skipped


def _compare_file_id(
    expected: dict[str, Any], actual: dict[str, Any]
) -> bool | None:
    expected_key = _identity_key(expected)
    actual_key = _identity_key(actual)
    if expected_key is None or actual_key is None:
        return None
    return expected_key == actual_key


def _compare_snapshots(
    expected: dict[str, Any], actual: dict[str, Any]
) -> dict[str, bool | None]:
    checks: dict[str, bool | None] = {
        "file_id_unchanged": _compare_file_id(expected, actual),
        "size_unchanged": None,
        "mtime_unchanged": None,
        "ctime_unchanged": None,
        "regular_file": actual.get("regular_file") is True,
    }
    expected_size = expected.get("size")
    actual_size = actual.get("size")
    if expected_size is not None and actual_size is not None:
        checks["size_unchanged"] = expected_size == actual_size
    expected_mtime = expected.get("mtime_ns")
    actual_mtime = actual.get("mtime_ns")
    if expected_mtime is not None and actual_mtime is not None:
        checks["mtime_unchanged"] = expected_mtime == actual_mtime
    expected_ctime = expected.get("ctime_ns")
    actual_ctime = actual.get("ctime_ns")
    if expected_ctime is not None and actual_ctime is not None:
        checks["ctime_unchanged"] = expected_ctime == actual_ctime
    return checks


def _any_false(checks: dict[str, bool | None], *names: str) -> bool:
    return any(checks.get(name) is False for name in names)


def _identity_document(
    selection: ArtifactSourceSelection,
    *,
    status: str,
    opened: dict[str, Any] | None = None,
    post_read: dict[str, Any] | None = None,
    checks: dict[str, bool | None] | None = None,
    reason: str | None = None,
    error: BaseException | None = None,
) -> dict[str, Any]:
    identity: dict[str, Any] = {
        "schema": ARTIFACT_SOURCE_IDENTITY_SCHEMA,
        "status": status,
        # ``pre``/``post`` are the compact contract consumed by retained
        # artifact metadata.  The more explicit names remain available for
        # diagnostics and callers that need to distinguish the open check
        # from the final post-read check.
        "pre": dict(selection.selection_identity),
        "post": dict(post_read) if post_read is not None else None,
        "selection": dict(selection.selection_identity),
        "opened": dict(opened) if opened is not None else None,
        "post_read": dict(post_read) if post_read is not None else None,
        "available_fields": _identity_fields_available(selection.selection_identity),
        "missing_identity_fields": _missing_identity_fields(selection),
        "shared_file": bool(selection.shared_file),
        "shared_paths": [
            _safe_relative_path(path) for path in selection.shared_paths[:_MAX_SHARED_PATHS]
        ],
        "shared_path_count": int(selection.shared_path_count),
        "shared_paths_omitted": int(selection.shared_paths_omitted),
        "capabilities": dict(selection.capabilities),
        "identity_verified": status in {SOURCE_STATUS_VERIFIED, SOURCE_STATUS_SHARED_FILE},
    }
    if checks is not None:
        identity["checks"] = dict(checks)
    if reason is not None:
        identity["reason"] = _safe_display_text(reason, limit=96)
    if error is not None:
        identity["error"] = _safe_error_metadata(error)
    return identity


@dataclass(frozen=True)
class ArtifactSourceReadResult:
    """The bounded bytes and JSON-safe provenance for one selected source."""

    selection: ArtifactSourceSelection
    status: str
    data: bytes | None
    source_identity: dict[str, Any]
    reason: str | None = None
    read_length: int = 0
    content_sha256: str | None = None

    @property
    def ok(self) -> bool:
        return self.data is not None and self.status in {
            SOURCE_STATUS_VERIFIED,
            SOURCE_STATUS_SHARED_FILE,
        }

    @property
    def raw_bytes(self) -> bytes | None:
        """Alias for callers that name the pre-redaction payload explicitly."""

        return self.data

    def artifact_identity(
        self,
        name: str,
        role: ConstructorRole = ConstructorRole.RAW,
    ) -> ArtifactIdentity:
        """Return the content identity of verified bytes.

        Raises :class:`ValueError` for any result that was not verified; an
        unverified read never yields an identity.
        """

        if not self.ok or self.data is None or self.content_sha256 is None:
            raise ValueError("artifact source read was not verified")
        identity = ArtifactIdentity(name, self.content_sha256, role)
        identity.verify_bytes(self.data)
        return identity

    def to_metadata(self) -> dict[str, Any]:
        metadata: dict[str, Any] = {
            "schema": ARTIFACT_SOURCE_READ_SCHEMA,
            "path": _safe_relative_path(self.selection.relative_path),
            "status": self.status,
            "read_length": int(self.read_length),
            "source_identity": dict(self.source_identity),
        }
        if self.data is not None:
            metadata["source_bytes"] = len(self.data)
        if self.content_sha256 is not None:
            metadata["source_sha256"] = self.content_sha256
        if self.reason is not None:
            metadata["reason"] = _safe_display_text(self.reason, limit=96)
        return metadata


class _SourceOpenFailure(Exception):
    def __init__(
        self,
        status: str,
        reason: str,
        *,
        error: BaseException | None = None,
        opened: dict[str, Any] | None = None,
        checks: dict[str, bool | None] | None = None,
    ) -> None:
        super().__init__(reason)
        self.status = status
        self.reason = reason
        self.error = error
        self.opened = opened
        self.checks = checks or {}


@dataclass
class _OpenedSource:
    fd: object
    fds: list[object]
    opened_identity: dict[str, Any]
    checks: dict[str, bool | None]
    windows: bool = False
    read_length: int = 0

    def read(self, max_bytes: int) -> bytes:
        data = bytearray()
        self.read_length = 0
        while len(data) < max_bytes:
            count = min(max_bytes - len(data), _READ_CHUNK_BYTES)
            if self.windows:
                chunk = _windows_read_handle(self.fd, count)
            else:
                chunk = os.read(self.fd, count)
            if not chunk:
                break
            data.extend(chunk)
            self.read_length += len(chunk)
        return bytes(data)

    def snapshot(self) -> dict[str, Any]:
        if self.windows:
            return _windows_handle_identity(self.fd)
        return _identity_snapshot(os.fstat(self.fd))

    def close(self) -> None:
        for fd in reversed(self.fds):
            try:
                if self.windows:
                    _windows_close_handle(fd)
                else:
                    os.close(fd)
            except OSError:
                pass
        self.fds.clear()


def _open_error_status(error: BaseException) -> tuple[str, str]:
    number = _safe_errno(error)
    if number == errno.ELOOP:
        return SOURCE_STATUS_LINK_REJECTED, "link_not_followed"
    if number in {errno.ENOENT, errno.ENOTDIR}:
        return SOURCE_STATUS_IDENTITY_DRIFT, "source_path_changed"
    return SOURCE_STATUS_READ_ERROR, "open_error"


def _open_selected_source_windows(selection: ArtifactSourceSelection) -> _OpenedSource:
    if not _WINDOWS_HANDLE_API_AVAILABLE:
        raise _SourceOpenFailure(
            SOURCE_STATUS_PLATFORM_LIMITED,
            "windows_handle_api_unavailable",
        )
    missing_fields = _missing_identity_fields(selection)
    if missing_fields:
        raise _SourceOpenFailure(
            SOURCE_STATUS_PLATFORM_LIMITED,
            "identity_fields_unavailable",
            checks={
                "identity_fields_complete": False,
                "identity_fields_missing": len(missing_fields),
            },
        )

    handles: list[object] = []
    checks: dict[str, bool | None] = {
        "root_anchored": True,
        "ancestor_chain_unchanged": True,
        "windows_reparse_rejected": True,
        "windows_path_contained": True,
    }
    try:
        root_handle = _windows_open_path(selection.root, directory=True)
        handles.append(root_handle)
        opened_root = _windows_handle_identity(root_handle)
        root_checks = _compare_snapshots(selection.root_identity, opened_root)
        checks["root_identity_unchanged"] = root_checks["file_id_unchanged"]
        checks["root_directory"] = opened_root.get("directory") is True
        if opened_root.get("reparse_point") is True:
            raise _SourceOpenFailure(
                SOURCE_STATUS_LINK_REJECTED,
                "root_reparse_point",
                opened=opened_root,
                checks=checks,
            )
        if checks["root_identity_unchanged"] is None:
            raise _SourceOpenFailure(
                SOURCE_STATUS_PLATFORM_LIMITED,
                "root_identity_unavailable",
                opened=opened_root,
                checks=checks,
            )
        if checks["root_identity_unchanged"] is False or not checks["root_directory"]:
            raise _SourceOpenFailure(
                SOURCE_STATUS_IDENTITY_DRIFT,
                "root_identity_changed",
                opened=opened_root,
                checks=checks,
            )
        root_final_path = _windows_normalize_final_path(_windows_final_path(root_handle))

        for index, (_, expected) in enumerate(selection.ancestor_identities):
            ancestor_path = selection.root.joinpath(*selection.parts[: index + 1])
            if _windows_path_is_reparse_point(ancestor_path):
                raise _SourceOpenFailure(
                    SOURCE_STATUS_LINK_REJECTED,
                    "ancestor_reparse_point",
                    checks={**checks, "windows_reparse_rejected": False},
                )
            try:
                directory_handle = _windows_open_path(ancestor_path, directory=True)
            except OSError as error:
                status, reason = _open_error_status(error)
                raise _SourceOpenFailure(
                    status,
                    reason,
                    error=error,
                    checks={**checks, "ancestor_chain_unchanged": False},
                ) from error
            handles.append(directory_handle)
            opened_directory = _windows_handle_identity(directory_handle)
            ancestor_check = _compare_file_id(expected, opened_directory)
            checks[f"ancestor_{index}_identity_unchanged"] = ancestor_check
            if opened_directory.get("reparse_point") is True:
                raise _SourceOpenFailure(
                    SOURCE_STATUS_LINK_REJECTED,
                    "ancestor_reparse_point",
                    opened=opened_directory,
                    checks={**checks, "windows_reparse_rejected": False},
                )
            if ancestor_check is None:
                raise _SourceOpenFailure(
                    SOURCE_STATUS_PLATFORM_LIMITED,
                    "ancestor_identity_unavailable",
                    opened=opened_directory,
                    checks={**checks, "ancestor_chain_unchanged": None},
                )
            checks["ancestor_chain_unchanged"] = bool(
                checks["ancestor_chain_unchanged"] and ancestor_check
            )
            if ancestor_check is False or opened_directory.get("directory") is not True:
                raise _SourceOpenFailure(
                    SOURCE_STATUS_IDENTITY_DRIFT,
                    "ancestor_identity_changed",
                    opened=opened_directory,
                    checks=checks,
                )
            ancestor_final_path = _windows_normalize_final_path(
                _windows_final_path(directory_handle)
            )
            if not _windows_path_is_within(root_final_path, ancestor_final_path):
                raise _SourceOpenFailure(
                    SOURCE_STATUS_LINK_REJECTED,
                    "ancestor_path_escape",
                    opened=opened_directory,
                    checks={**checks, "windows_path_contained": False},
                )

        final_handle = _windows_open_path(selection.path, directory=False)
        handles.append(final_handle)
        opened = _windows_handle_identity(final_handle)
        if opened.get("reparse_point") is True:
            raise _SourceOpenFailure(
                SOURCE_STATUS_LINK_REJECTED,
                "source_reparse_point",
                opened=opened,
                checks={**checks, "windows_reparse_rejected": False},
            )
        opened_final_path = _windows_normalize_final_path(_windows_final_path(final_handle))
        if not _windows_path_is_within(root_final_path, opened_final_path):
            raise _SourceOpenFailure(
                SOURCE_STATUS_LINK_REJECTED,
                "source_path_escape",
                opened=opened,
                checks={**checks, "windows_path_contained": False},
            )
        file_checks = _compare_snapshots(selection.selection_identity, opened)
        checks.update(file_checks)
        if any(
            file_checks.get(name) is None
            for name in (
                "file_id_unchanged",
                "size_unchanged",
                "mtime_unchanged",
                "ctime_unchanged",
            )
        ):
            raise _SourceOpenFailure(
                SOURCE_STATUS_PLATFORM_LIMITED,
                "source_identity_unavailable",
                opened=opened,
                checks=checks,
            )
        if _any_false(
            file_checks,
            "file_id_unchanged",
            "size_unchanged",
            "mtime_unchanged",
            "ctime_unchanged",
        ):
            raise _SourceOpenFailure(
                SOURCE_STATUS_IDENTITY_DRIFT,
                "source_identity_changed_before_read",
                opened=opened,
                checks=checks,
            )
        if opened.get("regular_file") is not True:
            raise _SourceOpenFailure(
                SOURCE_STATUS_IDENTITY_DRIFT,
                "source_not_regular_file",
                opened=opened,
                checks=checks,
            )
        return _OpenedSource(
            fd=final_handle,
            fds=handles,
            opened_identity=opened,
            checks=checks,
            windows=True,
        )
    except _SourceOpenFailure:
        for handle in reversed(handles):
            _windows_close_handle(handle)
        raise
    except OSError as error:
        status, reason = _open_error_status(error)
        for handle in reversed(handles):
            _windows_close_handle(handle)
        raise _SourceOpenFailure(status, reason, error=error, checks=checks) from error


def _open_selected_source(selection: ArtifactSourceSelection) -> _OpenedSource:
    if os.name == "nt":
        return _open_selected_source_windows(selection)
    if not _SECURE_RELATIVE_OPEN_AVAILABLE:
        raise _SourceOpenFailure(
            SOURCE_STATUS_PLATFORM_LIMITED,
            "secure_relative_open_unavailable",
        )
    missing_fields = _missing_identity_fields(selection)
    if missing_fields:
        raise _SourceOpenFailure(
            SOURCE_STATUS_PLATFORM_LIMITED,
            "identity_fields_unavailable",
            checks={
                "identity_fields_complete": False,
                "identity_fields_missing": len(missing_fields),
            },
        )

    directory_flags = os.O_RDONLY | _O_CLOEXEC | _O_DIRECTORY | _O_NOFOLLOW
    # A regular source can become a FIFO after selection. Acquire without
    # blocking, then reject non-regular/changed objects using fstat below.
    file_flags = os.O_RDONLY | _O_CLOEXEC | _O_NOFOLLOW | _O_NONBLOCK
    fds: list[int] = []
    checks: dict[str, bool | None] = {
        "root_anchored": True,
        "ancestor_chain_unchanged": True,
    }
    try:
        root_fd = os.open(str(selection.root), directory_flags)
        fds.append(root_fd)
        opened_root = _identity_snapshot(os.fstat(root_fd))
        root_checks = _compare_snapshots(selection.root_identity, opened_root)
        checks["root_identity_unchanged"] = root_checks["file_id_unchanged"]
        checks["root_directory"] = opened_root.get("directory") is True
        if checks["root_identity_unchanged"] is None:
            raise _SourceOpenFailure(
                SOURCE_STATUS_PLATFORM_LIMITED,
                "root_identity_unavailable",
                opened=opened_root,
                checks=checks,
            )
        if checks["root_identity_unchanged"] is False or not checks["root_directory"]:
            raise _SourceOpenFailure(
                SOURCE_STATUS_IDENTITY_DRIFT,
                "root_identity_changed",
                opened=opened_root,
                checks=checks,
            )

        current_fd = root_fd
        for index, (component, expected) in enumerate(selection.ancestor_identities):
            try:
                directory_fd = os.open(component, directory_flags, dir_fd=current_fd)
            except OSError as error:
                status, reason = _open_error_status(error)
                raise _SourceOpenFailure(
                    status,
                    reason,
                    error=error,
                    checks={**checks, "ancestor_chain_unchanged": False},
                ) from error
            fds.append(directory_fd)
            opened_directory = _identity_snapshot(os.fstat(directory_fd))
            ancestor_check = _compare_file_id(expected, opened_directory)
            checks[f"ancestor_{index}_identity_unchanged"] = ancestor_check
            if ancestor_check is None:
                raise _SourceOpenFailure(
                    SOURCE_STATUS_PLATFORM_LIMITED,
                    "ancestor_identity_unavailable",
                    opened=opened_directory,
                    checks={**checks, "ancestor_chain_unchanged": None},
                )
            checks["ancestor_chain_unchanged"] = bool(
                checks["ancestor_chain_unchanged"] and ancestor_check
            )
            if ancestor_check is False or opened_directory.get("directory") is not True:
                raise _SourceOpenFailure(
                    SOURCE_STATUS_IDENTITY_DRIFT,
                    "ancestor_identity_changed",
                    opened=opened_directory,
                    checks=checks,
                )
            current_fd = directory_fd

        final_fd = os.open(selection.parts[-1], file_flags, dir_fd=current_fd)
        fds.append(final_fd)
        opened = _identity_snapshot(os.fstat(final_fd))
        file_checks = _compare_snapshots(selection.selection_identity, opened)
        checks.update(file_checks)
        if any(
            file_checks.get(name) is None
            for name in (
                "file_id_unchanged",
                "size_unchanged",
                "mtime_unchanged",
                "ctime_unchanged",
            )
        ):
            raise _SourceOpenFailure(
                SOURCE_STATUS_PLATFORM_LIMITED,
                "source_identity_unavailable",
                opened=opened,
                checks=checks,
            )
        if _any_false(
            file_checks,
            "file_id_unchanged",
            "size_unchanged",
            "mtime_unchanged",
            "ctime_unchanged",
        ):
            raise _SourceOpenFailure(
                SOURCE_STATUS_IDENTITY_DRIFT,
                "source_identity_changed_before_read",
                opened=opened,
                checks=checks,
            )
        if opened.get("regular_file") is not True:
            raise _SourceOpenFailure(
                SOURCE_STATUS_IDENTITY_DRIFT,
                "source_not_regular_file",
                opened=opened,
                checks=checks,
            )
        return _OpenedSource(
            fd=final_fd,
            fds=fds,
            opened_identity=opened,
            checks=checks,
        )
    except _SourceOpenFailure:
        for fd in reversed(fds):
            try:
                os.close(fd)
            except OSError:
                pass
        raise
    except OSError as error:
        status, reason = _open_error_status(error)
        for fd in reversed(fds):
            try:
                os.close(fd)
            except OSError:
                pass
        raise _SourceOpenFailure(status, reason, error=error, checks=checks) from error


def read_selected_artifact(
    selection: ArtifactSourceSelection,
    *,
    max_bytes: int,
    expected_sha256: str | None = None,
) -> ArtifactSourceReadResult:
    """Read one selection through a bounded, identity-checked descriptor.

    The file is opened with no-follow semantics through an anchored directory
    descriptor or verified Windows handles. Reads continue on the same open
    file until EOF or ``max_bytes + 1`` bytes. Any source identity drift causes
    the bytes to be discarded and no retained-file claim should be made by the
    caller.

    ``expected_sha256`` (optional) must be a canonical lowercase SHA-256 hex
    digest.  It is compared with the digest of the verified bytes only after
    every identity check passes; a mismatch discards the bytes with status
    ``digest_mismatch``.
    """

    if isinstance(max_bytes, bool) or not isinstance(max_bytes, int) or max_bytes < 0:
        raise ValueError("max_bytes must be a non-negative integer")
    if max_bytes > MAX_READ_BYTES:
        raise ValueError(f"max_bytes exceeds the bounded limit of {MAX_READ_BYTES}")
    if not isinstance(selection, ArtifactSourceSelection):
        raise TypeError("selection must be an ArtifactSourceSelection")
    if expected_sha256 is not None:
        expected_sha256 = canonical_sha256(expected_sha256)

    selection_size = selection.selection_identity.get("size")
    base_checks: dict[str, bool | None] = {
        "shared_file": bool(selection.shared_file),
    }
    if isinstance(selection_size, int) and selection_size > max_bytes:
        identity = _identity_document(
            selection,
            status=SOURCE_STATUS_BUDGET_EXCEEDED,
            checks={**base_checks, "size_within_budget": False},
            reason="source_size_exceeds_budget",
        )
        return ArtifactSourceReadResult(
            selection=selection,
            status=SOURCE_STATUS_BUDGET_EXCEEDED,
            data=None,
            source_identity=identity,
            reason="source_size_exceeds_budget",
        )

    try:
        opened = _open_selected_source(selection)
    except _SourceOpenFailure as failure:
        checks = {**base_checks, **failure.checks}
        identity = _identity_document(
            selection,
            status=failure.status,
            opened=failure.opened,
            checks=checks,
            reason=failure.reason,
            error=failure.error,
        )
        return ArtifactSourceReadResult(
            selection=selection,
            status=failure.status,
            data=None,
            source_identity=identity,
            reason=failure.reason,
        )

    raw: bytes | None = None
    try:
        try:
            raw = opened.read(max_bytes + 1)
        except OSError as error:
            identity = _identity_document(
                selection,
                status=SOURCE_STATUS_READ_ERROR,
                opened=opened.opened_identity,
                checks={**opened.checks, **base_checks, "read_succeeded": False},
                reason="read_error",
                error=error,
            )
            return ArtifactSourceReadResult(
                selection=selection,
                status=SOURCE_STATUS_READ_ERROR,
                data=None,
                source_identity=identity,
                reason="read_error",
                read_length=opened.read_length,
            )

        try:
            post_read = opened.snapshot()
        except OSError as error:
            identity = _identity_document(
                selection,
                status=SOURCE_STATUS_READ_ERROR,
                opened=opened.opened_identity,
                checks={**opened.checks, **base_checks, "post_read_available": False},
                reason="post_read_stat_error",
                error=error,
            )
            return ArtifactSourceReadResult(
                selection=selection,
                status=SOURCE_STATUS_READ_ERROR,
                data=None,
                source_identity=identity,
                reason="post_read_stat_error",
                read_length=len(raw),
            )

        post_checks = _compare_snapshots(opened.opened_identity, post_read)
        checks = {**opened.checks, **base_checks, **post_checks}
        checks["read_succeeded"] = True
        checks["read_length_matches_size"] = (
            len(raw) == post_read.get("size")
            if post_read.get("size") is not None
            else None
        )
        checks["size_within_budget"] = len(raw) <= max_bytes
        if len(raw) > max_bytes or _any_false(
            checks,
            "file_id_unchanged",
            "size_unchanged",
            "mtime_unchanged",
            "ctime_unchanged",
            "regular_file",
            "ancestor_chain_unchanged",
            "read_length_matches_size",
        ):
            identity = _identity_document(
                selection,
                status=SOURCE_STATUS_IDENTITY_DRIFT,
                opened=opened.opened_identity,
                post_read=post_read,
                checks=checks,
                reason="source_identity_drift",
            )
            return ArtifactSourceReadResult(
                selection=selection,
                status=SOURCE_STATUS_IDENTITY_DRIFT,
                data=None,
                source_identity=identity,
                reason="source_identity_drift",
                read_length=len(raw),
            )

        critical_checks = (
            "root_anchored",
            "root_identity_unchanged",
            "root_directory",
            "ancestor_chain_unchanged",
            "file_id_unchanged",
            "size_unchanged",
            "mtime_unchanged",
            "ctime_unchanged",
            "regular_file",
            "read_length_matches_size",
            "size_within_budget",
        )
        if not _selection_identity_is_supported(selection) or not _all_checks_true(
            checks, *critical_checks
        ):
            identity = _identity_document(
                selection,
                status=SOURCE_STATUS_PLATFORM_LIMITED,
                opened=opened.opened_identity,
                post_read=post_read,
                checks=checks,
                reason="identity_verification_unavailable",
            )
            return ArtifactSourceReadResult(
                selection=selection,
                status=SOURCE_STATUS_PLATFORM_LIMITED,
                data=None,
                source_identity=identity,
                reason="identity_verification_unavailable",
                read_length=len(raw),
            )

        content_sha256 = bytes_sha256(raw)
        if expected_sha256 is not None:
            checks["digest_matches"] = content_sha256 == expected_sha256
            if not checks["digest_matches"]:
                identity = _identity_document(
                    selection,
                    status=SOURCE_STATUS_DIGEST_MISMATCH,
                    opened=opened.opened_identity,
                    post_read=post_read,
                    checks=checks,
                    reason="source_digest_mismatch",
                )
                return ArtifactSourceReadResult(
                    selection=selection,
                    status=SOURCE_STATUS_DIGEST_MISMATCH,
                    data=None,
                    source_identity=identity,
                    reason="source_digest_mismatch",
                    read_length=len(raw),
                )

        if selection.shared_file:
            status = SOURCE_STATUS_SHARED_FILE
        else:
            status = SOURCE_STATUS_VERIFIED
        identity = _identity_document(
            selection,
            status=status,
            opened=opened.opened_identity,
            post_read=post_read,
            checks=checks,
        )
        return ArtifactSourceReadResult(
            selection=selection,
            status=status,
            data=raw,
            source_identity=identity,
            read_length=len(raw),
            content_sha256=content_sha256,
        )
    finally:
        opened.close()
