"""Durable JSONL exports for prompt provenance tables.

Prompt tables are terminal artifacts.  They need the same local-directory
atomic replacement semantics as the manifest while retaining a canonical
zero-byte representation when there are no rows.
"""

from __future__ import annotations

import errno
import hashlib
import json
import os
from pathlib import Path
import tempfile
from typing import Mapping, Sequence

from libreevolve.core.jsonl import strict_json_dumps


class AtomicJsonlExportError(RuntimeError):
    """Raised when a prompt-table export cannot be committed atomically."""

    def __init__(self, path: Path, operation: str, cause: BaseException):
        self.artifact_name = Path(path).name
        self.operation = operation
        self.cause = cause
        super().__init__(
            f"{self.artifact_name} atomic JSONL export failed during {operation}"
        )


class CommittedJsonlPayloadMismatchError(RuntimeError):
    """Raised when the bytes read after replacement differ from the export."""

    def __init__(self, expected: bytes, committed: bytes):
        self.expected_bytes = len(expected)
        self.committed_bytes = len(committed)
        self.expected_sha256 = hashlib.sha256(expected).hexdigest()
        self.committed_sha256 = hashlib.sha256(committed).hexdigest()
        super().__init__(
            "committed JSONL payload differs from the serialized export "
            f"(expected {self.expected_bytes} bytes, got {self.committed_bytes})"
        )


def write_atomic_jsonl_records(
    path: Path,
    records: Sequence[Mapping[str, object]],
) -> dict[str, object]:
    """Replace *path* with a strict JSONL stream and return committed metadata.

    The payload is serialized before the destination is touched.  A zero-row
    export therefore commits exactly zero bytes, while a failed serialization
    or replacement leaves any existing destination unchanged.  Temporary
    files are created beside the destination so ``os.replace`` remains a
    same-filesystem operation.
    """

    path = Path(path)
    temporary_path: Path | None = None
    operation = "prepare_parent"
    primary_exc: BaseException | None = None
    payload = b""
    committed_payload = b""
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        operation = "serialize"
        text = ""
        if records:
            text = "\n".join(strict_json_dumps(record) for record in records) + "\n"
        payload = text.encode("utf-8")
        if _count_committed_jsonl_records(payload) != len(records):
            raise ValueError("serialized JSONL record count differs from expected count")

        operation = "write_temp"
        with tempfile.NamedTemporaryFile(
            "wb",
            dir=path.parent,
            prefix=f".{path.name}.",
            suffix=".tmp",
            delete=False,
        ) as handle:
            temporary_path = Path(handle.name)
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        operation = "commit"
        os.replace(temporary_path, path)
        _fsync_parent_directory(path.parent)
        operation = "verify"
        committed_payload = path.read_bytes()
        if committed_payload != payload:
            raise CommittedJsonlPayloadMismatchError(payload, committed_payload)
        committed_record_count = _count_committed_jsonl_records(committed_payload)
        if committed_record_count != len(records):
            raise ValueError(
                "committed JSONL record count differs from serialized export"
            )
    except BaseException as exc:
        primary_exc = exc

    cleanup_exc = _cleanup_temporary_path(temporary_path)
    if primary_exc is not None:
        _attach_cleanup_context(primary_exc, cleanup_exc)
        _raise_export_failure(path, operation, primary_exc)
    if cleanup_exc is not None:
        _raise_export_failure(path, "cleanup", cleanup_exc)

    return {
        "record_count": _count_committed_jsonl_records(committed_payload),
        "bytes": len(committed_payload),
        "sha256": hashlib.sha256(committed_payload).hexdigest(),
    }


def _count_committed_jsonl_records(payload: bytes) -> int:
    """Count the strict JSON object lines in a serialized byte payload."""

    if not payload:
        return 0
    if not payload.endswith(b"\n"):
        raise ValueError("committed JSONL payload must end with a newline")
    lines = payload.splitlines()
    for line in lines:
        value = json.loads(line.decode("utf-8"))
        if not isinstance(value, dict):
            raise ValueError("committed JSONL records must be objects")
    return len(lines)


def _cleanup_temporary_path(path: Path | None) -> BaseException | None:
    if path is None:
        return None
    try:
        path.unlink()
    except FileNotFoundError:
        return None
    except BaseException as exc:
        return exc
    return None


def _attach_cleanup_context(
    primary: BaseException,
    cleanup: BaseException | None,
) -> None:
    if cleanup is None:
        return
    try:
        setattr(primary, "_libreevolve_artifact_cleanup_exception", cleanup)
    except BaseException:
        pass
    try:
        primary.add_note(
            "Temporary prompt-table export cleanup failed: "
            f"{cleanup.__class__.__name__}"
        )
    except BaseException:
        pass


def _raise_export_failure(
    path: Path,
    operation: str,
    exc: BaseException,
) -> None:
    if isinstance(exc, Exception):
        wrapped = AtomicJsonlExportError(path, operation, exc)
        cleanup = getattr(exc, "_libreevolve_artifact_cleanup_exception", None)
        if isinstance(cleanup, BaseException):
            _attach_cleanup_context(wrapped, cleanup)
        raise wrapped from exc
    try:
        setattr(
            exc,
            "_libreevolve_artifact_finalization",
            {"artifact_name": path.name, "operation": operation},
        )
        exc.add_note(
            f"Prompt-table export for {path.name} was interrupted during {operation}"
        )
    except BaseException:
        pass
    raise exc


_UNSUPPORTED_DIRECTORY_FSYNC_ERRNOS = frozenset(
    value
    for name in ("EINVAL", "ENOSYS", "ENOTSUP", "EOPNOTSUPP", "ENOTTY")
    if (value := getattr(errno, name, None)) is not None
)


def _directory_fsync_is_unsupported(exc: OSError) -> bool:
    if exc.errno in _UNSUPPORTED_DIRECTORY_FSYNC_ERRNOS:
        return True
    # Windows may reject opening a directory for a file descriptor even when
    # the sibling file was written successfully.  Keep this tolerance scoped
    # to the platform's permission errors; errno-less errors remain failures.
    return os.name == "nt" and exc.errno in {
        getattr(errno, "EACCES", None),
        getattr(errno, "EPERM", None),
    }


def _fsync_parent_directory(path: Path) -> None:
    """Best-effort directory fsync on platforms that expose directory fds."""

    try:
        fd = os.open(path, os.O_RDONLY)
    except OSError as exc:
        if _directory_fsync_is_unsupported(exc):
            return
        raise
    try:
        try:
            os.fsync(fd)
        except OSError as exc:
            if _directory_fsync_is_unsupported(exc):
                return
            raise
    finally:
        os.close(fd)
