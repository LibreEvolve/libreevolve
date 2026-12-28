"""Identity of an explicitly selected set of local matrix artifacts.

The inventory is a local integrity record, not proof of origin or publication.
Reads require descriptor-relative, no-follow filesystem operations and fail closed
where those operations are unavailable. The caller chooses the root and names.
"""

from __future__ import annotations

from collections.abc import Iterable
from contextlib import ExitStack
import hashlib
import os
from pathlib import Path
import stat
import unicodedata

from ._evidence import is_sha256, record_digest
from ._path_policy import safe_relative_path

SCHEMA = "libreevolve.matrix_artifact_inventory.v1"
DEFAULT_MAX_FILES = 128
DEFAULT_MAX_BYTES = 64 * 1024 * 1024
MAX_NAME_LENGTH = 4096
MAX_NAME_COMPONENTS = 64
_CHUNK = 64 * 1024


class InventoryError(ValueError):
    """A selection cannot be inventoried safely; messages omit paths."""


def _limits(max_files: int, max_bytes: int) -> None:
    if type(max_files) is not int or max_files < 0:
        raise InventoryError("invalid file limit")
    if type(max_bytes) is not int or max_bytes < 0:
        raise InventoryError("invalid byte limit")


def _names(names: Iterable[str], max_files: int) -> list[str]:
    if isinstance(names, (str, bytes)):
        raise InventoryError("invalid selection")
    result = []
    aliases: dict[tuple[str, ...], tuple[str, ...]] = {}
    terminals: set[tuple[str, ...]] = set()
    try:
        for name in names:
            if len(result) >= max_files:
                raise InventoryError("file limit exceeded")
            if (not isinstance(name, str) or len(name) > MAX_NAME_LENGTH
                    or name.count("/") >= MAX_NAME_COMPONENTS):
                raise InventoryError("invalid relative name")
            path = safe_relative_path(name)
            if path is None or "\\" in name or path.as_posix() != name or name == ".":
                raise InventoryError("invalid relative name")
            parts = tuple(name.split("/"))
            for index in range(1, len(parts) + 1):
                prefix = parts[:index]
                key = tuple(unicodedata.normalize("NFC", part).casefold() for part in prefix)
                if key in terminals or (
                    key in aliases and (aliases[key] != prefix or index == len(parts))
                ):
                    raise InventoryError("conflicting names")
                aliases[key] = prefix
            terminals.add(key)
            result.append(name)
    except TypeError:
        raise InventoryError("invalid selection") from None
    return sorted(result)


def _open_root(root: str | Path, stack: ExitStack) -> int:
    """Open one component at a time so no link becomes an unchecked ancestor."""
    if root == "":
        raise InventoryError("empty root")
    # Path drops redundant dots and separators but preserves anchors and '..'.
    parts = Path(root).parts or (".",)
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    fd = os.open(parts[0], flags)
    for part in parts[1:]:
        parent = fd
        try:
            fd = os.open(part, flags, dir_fd=parent)
        finally:
            os.close(parent)
    stack.callback(os.close, fd)
    return fd


def _open_member(
    root_fd: int,
    name: str,
    stack: ExitStack,
    pinned: dict[tuple[str, ...], int] | None = None,
) -> tuple[int, list[tuple[int, int, int]]]:
    parts = tuple(name.split("/"))
    directory = root_fd
    ancestors = []
    # Retain at most one path's worth of directory descriptors across members.
    # Verification always walks from the root with an empty cache.
    with ExitStack() as walk:
        for index, part in enumerate(parts[:-1], 1):
            prefix = parts[:index]
            fd = pinned.get(prefix) if pinned is not None else None
            if fd is None:
                flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
                fd = os.open(part, flags, dir_fd=directory)
                if pinned is not None and len(pinned) < MAX_NAME_COMPONENTS - 1:
                    stack.callback(os.close, fd)
                    pinned[prefix] = fd
                else:
                    walk.callback(os.close, fd)
            directory = fd
            info = os.fstat(fd)
            # Include change time because closed directories can lose their inode
            # to a replacement before the final walk.
            ancestors.append((info.st_dev, info.st_ino, info.st_ctime_ns))
        fd = os.open(parts[-1], os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
        stack.callback(os.close, fd)
        return fd, ancestors


def _version(info: os.stat_result) -> tuple[int, int, int]:
    return info.st_size, info.st_mtime_ns, info.st_ctime_ns


def inventory_artifacts(
    root: str | Path,
    names: Iterable[str],
    *,
    max_files: int = DEFAULT_MAX_FILES,
    max_bytes: int = DEFAULT_MAX_BYTES,
) -> dict:
    """Inventory explicit names, bounding count and total bytes before reading.

    Records contain sorted POSIX relative names, byte lengths, content SHA-256,
    and a digest over the schema and file records in canonical JSON. Names are
    limited to 4096 characters and 64 components. Each path is checked again
    from the open root after hashing. These checks are sequential and cannot
    guarantee an atomic snapshot. No file contents or root path are returned.
    """
    _limits(max_files, max_bytes)
    selected = _names(names, max_files)
    if (
        not all(hasattr(os, flag) for flag in ("O_NOFOLLOW", "O_DIRECTORY", "O_NONBLOCK"))
        or os.open not in os.supports_dir_fd
    ):
        raise InventoryError("safe file access unavailable")
    try:
        with ExitStack() as stack:
            root_fd = _open_root(root, stack)
            pinned: dict[tuple[str, ...], int] = {}
            members = []
            total = 0
            for name in selected:
                fd, ancestors = _open_member(root_fd, name, stack, pinned)
                info = os.fstat(fd)
                if not stat.S_ISREG(info.st_mode):
                    raise InventoryError("member is not a regular file")
                total += info.st_size
                if total > max_bytes:
                    raise InventoryError("byte limit exceeded")
                members.append((name, fd, ancestors, info))
            files = []
            for name, fd, _, before in members:
                digest = hashlib.sha256()
                length = 0
                while True:
                    chunk = os.read(fd, min(_CHUNK, before.st_size - length + 1))
                    if not chunk:
                        break
                    length += len(chunk)
                    if length > before.st_size:
                        raise InventoryError("member changed during read")
                    digest.update(chunk)
                if length != before.st_size or _version(before) != _version(os.fstat(fd)):
                    raise InventoryError("member changed during read")
                files.append({"path": name, "size_bytes": length, "sha256": digest.hexdigest()})

            # A rename can detach an entire subtree without changing the leaf.
            for name, fd, ancestors, before in members:
                with ExitStack() as verification:
                    current, parents = _open_member(root_fd, name, verification)
                    if ancestors != parents or not os.path.sameopenfile(fd, current):
                        raise InventoryError("member path changed during read")
                    if _version(before) != _version(os.fstat(current)):
                        raise InventoryError("member changed during read")
    except (OSError, ValueError, TypeError):
        raise InventoryError("cannot safely read selected artifacts") from None
    record = {"schema": SCHEMA, "files": files}
    return {**record, "sha256": record_digest(record)}


def recheck_inventory(
    root: str | Path,
    record: object,
    *,
    max_files: int = DEFAULT_MAX_FILES,
    max_bytes: int = DEFAULT_MAX_BYTES,
) -> bool:
    """Re-read every claimed member and compare the complete canonical record."""
    _limits(max_files, max_bytes)
    if not isinstance(record, dict) or set(record) != {"schema", "files", "sha256"}:
        return False
    files = record.get("files")
    if (
        record.get("schema") != SCHEMA
        or not is_sha256(record.get("sha256"))
        or not isinstance(files, list)
        or len(files) > max_files
    ):
        return False
    for entry in files:
        if (
            not isinstance(entry, dict)
            or set(entry) != {"path", "size_bytes", "sha256"}
            or not isinstance(entry["path"], str)
            or type(entry["size_bytes"]) is not int
            or entry["size_bytes"] < 0
            or not is_sha256(entry["sha256"])
        ):
            return False
    try:
        fresh = inventory_artifacts(
            root, (entry["path"] for entry in files), max_files=max_files, max_bytes=max_bytes
        )
    except InventoryError:
        return False
    return fresh == record
