"""Standalone, immutable content-addressed candidate workspace snapshots.

``save`` returns the SHA-256 key of a versioned JSON index. ``load`` accepts
that key and verifies both the index and every referenced object. The store
never changes the existing workspace persistence or garbage collection policy.
It requires POSIX-style no-follow, descriptor-relative operations and hard links.
"""

from __future__ import annotations

import base64
from collections.abc import Iterator
from contextlib import contextmanager
import errno
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import stat
import time

from libreevolve.core.candidate import (
    CandidateWorkspace,
    DEFAULT_MAX_CANDIDATE_FILE_CHARS,
    DEFAULT_MAX_CANDIDATE_TOTAL_CHARS,
    validate_candidate_workspace_limits,
)

_KEY = re.compile(r"[0-9a-f]{64}\Z")
_SCHEMA = "libreevolve.cas_workspace.v1"
_MAX_INDEX_BYTES = 2 * 1024 * 1024


def _digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _key(value: object) -> str:
    if not isinstance(value, str) or _KEY.fullmatch(value) is None:
        raise ValueError("Invalid SHA-256 key")
    return value


class CASWorkspaceStore:
    """Store workspace snapshots with UTF-8 JSON indexes of at most 2 MiB."""

    def __init__(self, run_dir: str | Path):
        self.run_dir = Path(run_dir)

    @contextmanager
    def _folder(
        self, directory: str = "", *, create: bool = False, run_fd: int | None = None
    ) -> Iterator[int]:
        """Pin each parent until its child has been opened without following links."""
        if not hasattr(os, "O_NOFOLLOW") or not hasattr(os, "O_DIRECTORY"):
            raise NotImplementedError("CAS requires no-follow directory descriptors")
        flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW

        def open_child(parent: int, name: str) -> int:
            try:
                return os.open(name, flags, dir_fd=parent)
            except OSError as exc:
                if exc.errno in (errno.ELOOP, errno.ENOTDIR):
                    raise ValueError("CAS path contains a link or non-directory") from exc
                raise

        if run_fd is None:
            path = self.run_dir / directory
            current = Path(path.anchor or ".")
            parts = path.relative_to(current).parts
            fd = os.open(current, flags)
        else:
            current = self.run_dir
            parts = (directory,)
            fd = os.dup(run_fd)
        try:
            for part in parts:
                current /= part
                if hasattr(current, "is_junction") and current.is_junction():
                    raise ValueError("CAS path contains a link")
                try:
                    child = open_child(fd, part)
                except FileNotFoundError:
                    if not create:
                        raise
                    try:
                        os.mkdir(part, dir_fd=fd)
                    except FileExistsError:
                        pass  # Another writer may have created it.
                    child = open_child(fd, part)
                os.close(fd)
                fd = child
            yield fd
        finally:
            os.close(fd)

    def _read(self, directory: str, key: object, size: int | None = None) -> bytes:
        digest = _key(key)
        with self._folder(directory) as folder:
            return self._read_at(folder, directory, digest, size)

    @staticmethod
    def _read_at(folder: int, directory: str, digest: str, size: int | None) -> bytes:
        limit = _MAX_INDEX_BYTES if size is None else size
        flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
        try:
            fd = os.open(digest, flags, dir_fd=folder)
        except OSError as exc:
            if exc.errno == errno.ELOOP:
                raise ValueError(f"CAS entry is a link: {directory}/{digest}") from exc
            raise
        try:
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode):
                raise ValueError(f"CAS entry must be a regular file: {directory}/{digest}")
            # A concurrent publisher briefly owns a second name between
            # link and unlink. Wait at most 255 ms for that name to go away.
            for attempt in range(8):
                if info.st_nlink != 2:
                    break
                time.sleep(0.001 * 2**attempt)
                info = os.fstat(fd)
            if info.st_nlink != 1:
                raise ValueError(f"CAS entry has unexpected hard links: {directory}/{digest}")
            with os.fdopen(fd, "rb", closefd=False) as stream:
                data = stream.read(limit + 1)
        finally:
            os.close(fd)
        if len(data) > limit or (size is not None and len(data) != size) or _digest(data) != digest:
            raise ValueError(f"Corrupt {directory} entry: {digest}")
        return data

    def _put(self, folder: int, directory: str, data: bytes) -> str:
        digest = _digest(data)
        try:
            self._read_at(folder, directory, digest, len(data))
        except FileNotFoundError:
            self._publish(folder, digest, data)
            self._read_at(folder, directory, digest, len(data))
        return digest

    def _check_directory(self, folder: int, directory: str = "") -> None:
        try:
            with self._folder(directory) as current:
                if os.path.samestat(os.fstat(folder), os.fstat(current)):
                    return
        except FileNotFoundError:
            pass  # The original path disappeared without a replacement.
        raise ValueError("CAS directory changed during save")

    @staticmethod
    def _publish(folder: int, digest: str, data: bytes) -> None:
        temp = ".tmp-" + secrets.token_hex(16)
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW
        fd = os.open(temp, flags, 0o600, dir_fd=folder)
        try:
            with os.fdopen(fd, "wb") as stream:
                info = os.fstat(fd)
                if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                    raise ValueError("CAS temporary file must be regular with one link")
                stream.write(data)
                stream.flush()
                os.fsync(stream.fileno())
            try:
                os.link(temp, digest, src_dir_fd=folder, dst_dir_fd=folder, follow_symlinks=False)
            except FileExistsError:
                pass
        finally:
            os.unlink(temp, dir_fd=folder)

    def save(self, workspace: CandidateWorkspace) -> str:
        """Validate and save a workspace, returning its immutable index key."""
        record = workspace.to_dict()
        static = record.get("static_files", [])
        # Check every asset before writing anything, including otherwise valid text.
        if any("content_b64" not in item or "source_copy_path" in item for item in static):
            raise ValueError("CAS requires embedded static file content, not external references")
        blobs: dict[str, bytes] = {}
        files = {}
        for path, content in record["files"].items():
            data = content.encode("utf-8")
            digest = _digest(data)
            blobs[digest] = data
            files[path] = {"sha256": digest, "bytes": len(data)}
        static_index = []
        for item in static:
            entry = dict(item)
            data = base64.b64decode(entry.pop("content_b64"), validate=True)
            blobs[_digest(data)] = data
            static_index.append(entry)
        index = {
            "schema": _SCHEMA,
            "primary_file": record["primary_file"],
            "allowed_reserved_paths": record.get("allowed_reserved_paths", []),
            "files": files,
            "static_files": static_index,
        }
        encoded = json.dumps(index, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
        if len(encoded) > _MAX_INDEX_BYTES:
            raise ValueError(f"CAS workspace index exceeds {_MAX_INDEX_BYTES} bytes")
        with (
            self._folder(create=True) as run,
            self._folder("objects", run_fd=run, create=True) as objects,
        ):
            for data in blobs.values():
                self._put(objects, "objects", data)
            # Avoid publishing an index if the objects have already moved.
            self._check_directory(run)
            self._check_directory(objects, "objects")
            with self._folder("indexes", run_fd=run, create=True) as indexes:
                key = self._put(indexes, "indexes", encoded)
                # Pinned directories remain writable even after a rename.
                self._check_directory(indexes, "indexes")
                self._check_directory(objects, "objects")
                self._check_directory(run)
                return key

    def load(self, key: str) -> CandidateWorkspace:
        """Restore a snapshot after checking the index, bytes and workspace rules."""
        raw = self._read("indexes", key)
        try:
            index = json.loads(raw)
            if not isinstance(index, dict) or set(index) != {
                "schema", "primary_file", "allowed_reserved_paths", "files", "static_files"
            } or index["schema"] != _SCHEMA:
                raise ValueError("Unsupported CAS workspace index")
            if not isinstance(index["files"], dict) or not index["files"]:
                raise ValueError("Invalid CAS files")
            if not isinstance(index["static_files"], list):
                raise ValueError("Invalid CAS static files")
            for item in index["static_files"]:
                if not isinstance(item, dict) or "content_b64" in item or "source_copy_path" in item:
                    raise ValueError("Invalid CAS static entry")
            # Reject oversized manifests before expanding even a single object.
            validate_candidate_workspace_limits(
                dict.fromkeys(index["files"], ""), static_files=index["static_files"]
            )
            files = {}
            total_chars = 0
            for path, entry in index["files"].items():
                if not isinstance(entry, dict) or set(entry) != {"sha256", "bytes"}:
                    raise ValueError("Invalid CAS file entry")
                size = self._size(entry["bytes"])
                # UTF-8 uses at most four bytes per character.
                if size > 4 * DEFAULT_MAX_CANDIDATE_FILE_CHARS:
                    raise ValueError("CAS text file exceeds character limit")
                content = self._read("objects", entry["sha256"], size).decode("utf-8")
                total_chars += len(content)
                if len(content) > DEFAULT_MAX_CANDIDATE_FILE_CHARS or total_chars > DEFAULT_MAX_CANDIDATE_TOTAL_CHARS:
                    raise ValueError("CAS text exceeds character limit")
                files[path] = content
            static = []
            for item in index["static_files"]:
                entry = dict(item)
                data = self._read("objects", entry["sha256"], self._size(entry["bytes"]))
                entry["content_b64"] = base64.b64encode(data).decode("ascii")
                static.append(entry)
            return CandidateWorkspace.from_dict({
                "files": files,
                "primary_file": index["primary_file"],
                "allowed_reserved_paths": index["allowed_reserved_paths"],
                "static_files": static,
            })
        except (KeyError, TypeError, UnicodeError, json.JSONDecodeError) as exc:
            raise ValueError("Invalid CAS workspace index") from exc

    @staticmethod
    def _size(value: object) -> int:
        if isinstance(value, bool) or not isinstance(value, int) or value < 0:
            raise ValueError("Invalid CAS object length")
        return value
