"""Standalone, immutable content-addressed candidate workspace snapshots.

``save`` returns the SHA-256 key of a versioned JSON index. ``load`` accepts
that key and verifies both the index and every referenced object. The store
never changes the existing workspace persistence or garbage collection policy.
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import tempfile
import time

from libreevolve.core.candidate import (
    CandidateWorkspace,
    DEFAULT_MAX_CANDIDATE_FILE_CHARS,
    DEFAULT_MAX_CANDIDATE_TOTAL_CHARS,
    validate_candidate_workspace_limits,
)
from libreevolve.core.path_utils import is_path_link, linked_existing_ancestor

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

    def _entry_path(self, directory: str, digest: str) -> Path:
        target = self.run_dir / directory / digest
        if linked_existing_ancestor(target) is not None or is_path_link(target):
            raise ValueError(f"CAS path contains a link: {directory}/{digest}")
        return target

    def _read(self, directory: str, key: object, size: int | None = None) -> bytes:
        digest = _key(key)
        limit = _MAX_INDEX_BYTES if size is None else size
        target = self._entry_path(directory, digest)
        if not stat.S_ISREG(target.lstat().st_mode):
            raise ValueError(f"CAS entry must be a regular file: {directory}/{digest}")
        with target.open("rb") as stream:
            # A concurrent publisher briefly owns a second name between
            # link and unlink. Wait at most 255 ms for that name to go away.
            info = os.fstat(stream.fileno())
            for attempt in range(8):
                if info.st_nlink != 2:
                    break
                time.sleep(0.001 * 2**attempt)
                info = os.fstat(stream.fileno())
            if info.st_nlink != 1:
                raise ValueError(f"CAS entry has unexpected hard links: {directory}/{digest}")
            data = stream.read(limit + 1)
        if len(data) > limit or (size is not None and len(data) != size) or _digest(data) != digest:
            raise ValueError(f"Corrupt {directory} entry: {digest}")
        return data

    def _put(self, directory: str, data: bytes) -> str:
        digest = _digest(data)
        target = self._entry_path(directory, digest)
        folder = target.parent
        folder.mkdir(parents=True, exist_ok=True)
        if target.exists():
            self._read(directory, digest, len(data))
            return digest
        fd, temp = tempfile.mkstemp(prefix=".tmp-", dir=folder)
        try:
            with os.fdopen(fd, "wb") as stream:
                stream.write(data)
                stream.flush()
                os.fsync(stream.fileno())
            try:
                os.link(temp, target)
            except FileExistsError:
                pass
        finally:
            os.unlink(temp)
        self._read(directory, digest, len(data))
        return digest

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
        for data in blobs.values():
            self._put("objects", data)
        return self._put("indexes", encoded)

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
