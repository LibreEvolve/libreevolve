"""Offline, bounded description of the exact bytes in a workspace tree.

The manifest describes chunks; it does not store, fetch, or verify their data.
A consumer must verify chunk and file digests when it receives the bytes.
"""

from collections.abc import Mapping
from dataclasses import dataclass
import hashlib
import re
import sys
from typing import TypeGuard

from libreevolve.core.candidate import (
    find_candidate_path_collision,
    normalize_candidate_path,
    tree_sha256_from_digests,
)

SCHEMA = "libreevolve.remote_artifact_manifest.v1"
DEFAULT_CHUNK_SIZE = 64 * 1024
DEFAULT_MAX_FILES = 256
DEFAULT_MAX_BYTES = 12_000_000
DEFAULT_MAX_CHUNKS = 50_000
_DIGEST = re.compile(r"[0-9a-f]{64}\Z")
_EMPTY_DIGEST = hashlib.sha256(b"").hexdigest()


# Metadata participates in arithmetic, ordering and dictionary lookups.
# Require built-ins so subclasses cannot override those operations.
def _has_fields(record: object, fields: set[str]) -> TypeGuard[dict]:
    return (type(record) is dict and len(record) == len(fields)
            and all(type(key) is str and key in fields for key in record))


def _integer(value: object, name: str, minimum: int = 0) -> int:
    if type(value) is not int or value < minimum:
        raise ValueError(f"{name} must be an integer >= {minimum}")
    return value


def _digest(value: object) -> str:
    if type(value) is not str or _DIGEST.fullmatch(value) is None:
        raise ValueError("invalid SHA-256 digest")
    return value


def _limits(max_files: int, max_bytes: int, max_chunks: int) -> None:
    _integer(max_files, "max_files")
    _integer(max_bytes, "max_bytes")
    _integer(max_chunks, "max_chunks")


def _text_size(value: str) -> int:
    # Count before encoding so an oversized input is not copied into bytes.
    size = 0
    for char in str.__iter__(value):
        point = ord(char)
        if 0xD800 <= point <= 0xDFFF:
            raise ValueError("text must be valid UTF-8")
        size += 1 if point < 0x80 else 2 if point < 0x800 else 3 if point < 0x10000 else 4
    return size


def _snapshot(content: str | bytes | bytearray, limit: int) -> bytes:
    # Measure and copy the same storage, bypassing subclass conversion hooks.
    if type(content) is bytes:
        if len(content) <= limit:
            return content
    elif isinstance(content, str):
        if _text_size(content) <= limit:
            return str.encode(content, "utf-8")
    elif isinstance(content, (bytes, bytearray)):
        if sys.version_info >= (3, 12):
            # memoryview() now honors a subclass's __buffer__ override.
            base = bytes if isinstance(content, bytes) else bytearray
            view = base.__buffer__(content, 0)
        else:
            view = memoryview(content)
        with view:
            if view.nbytes <= limit:
                return view.tobytes()
    else:
        raise ValueError("file content must be text or bytes")
    raise ValueError("workspace exceeds manifest limits")


@dataclass(frozen=True)
class _File:
    path: str
    size: int
    sha256: str
    chunks: tuple[str, ...]


@dataclass(frozen=True)
class WorkspaceBlobManifest:
    """A versioned file-tree manifest; chunk order and repetitions matter."""

    chunk_size: int
    files: tuple[_File, ...]
    total_bytes: int
    chunk_count: int
    tree_sha256: str

    @classmethod
    def from_files(cls, files: Mapping[str, str | bytes | bytearray], *,
                   chunk_size: int = DEFAULT_CHUNK_SIZE,
                   max_files: int = DEFAULT_MAX_FILES,
                   max_bytes: int = DEFAULT_MAX_BYTES,
                   max_chunks: int = DEFAULT_MAX_CHUNKS) -> "WorkspaceBlobManifest":
        _limits(max_files, max_bytes, max_chunks)
        _integer(chunk_size, "chunk_size", 1)
        if not isinstance(files, Mapping) or len(files) > max_files:
            raise ValueError("invalid files or file count exceeds limit")
        normalized = {}
        total = chunks = 0
        for raw_path, content in files.items():
            if len(normalized) >= max_files:
                raise ValueError("file count exceeds limit")
            if type(raw_path) is not str:
                raise ValueError("file path must be a string")
            path = normalize_candidate_path(raw_path)
            if path in normalized:
                raise ValueError("duplicate normalized path")
            limit = min(max_bytes - total, (max_chunks - chunks) * chunk_size)
            data = _snapshot(content, limit)
            total += len(data)
            chunks += (len(data) + chunk_size - 1) // chunk_size
            normalized[path] = data
        if find_candidate_path_collision(normalized) is not None:
            raise ValueError("candidate paths collide")
        entries = []
        for path, data in sorted(normalized.items()):
            entries.append(_File(path, len(data), hashlib.sha256(data).hexdigest(),
                                 tuple(hashlib.sha256(data[i:i + chunk_size]).hexdigest()
                                       for i in range(0, len(data), chunk_size))))
        return cls(chunk_size, tuple(entries), total, chunks,
                   tree_sha256_from_digests({entry.path: entry.sha256 for entry in entries}))

    def to_dict(self) -> dict:
        return {"schema": SCHEMA, "chunk_size": self.chunk_size,
                "total_bytes": self.total_bytes, "chunk_count": self.chunk_count,
                "tree_sha256": self.tree_sha256,
                "files": [{"path": f.path, "size": f.size, "sha256": f.sha256,
                           "chunks": list(f.chunks)} for f in self.files]}

    @classmethod
    def from_dict(cls, record: object, *, max_files: int = DEFAULT_MAX_FILES,
                  max_bytes: int = DEFAULT_MAX_BYTES,
                  max_chunks: int = DEFAULT_MAX_CHUNKS) -> "WorkspaceBlobManifest":
        _limits(max_files, max_bytes, max_chunks)
        if not _has_fields(record, {
            "schema", "chunk_size", "total_bytes", "chunk_count", "tree_sha256", "files"
        }):
            raise ValueError("invalid manifest schema")
        schema = record["schema"]
        if type(schema) is not str or schema != SCHEMA:
            raise ValueError("invalid manifest schema")
        chunk_size = _integer(record["chunk_size"], "chunk_size", 1)
        total = _integer(record["total_bytes"], "total_bytes")
        count = _integer(record["chunk_count"], "chunk_count")
        tree = _digest(record["tree_sha256"])
        files = record["files"]
        if total > max_bytes or count > max_chunks or type(files) is not list or len(files) > max_files:
            raise ValueError("manifest exceeds limits")
        entries = []
        actual_bytes = actual_chunks = 0
        previous = None
        # Files and chunks share one digest namespace. Fixed-size chunking
        # also makes the ordered references and file digest determine each other.
        lengths: dict[str, int] = {_EMPTY_DIGEST: 0}
        chunks_by_file: dict[str, tuple[str, ...]] = {}
        file_by_chunks: dict[tuple[str, ...], str] = {}
        for item in files:
            if len(entries) >= max_files:
                raise ValueError("file count exceeds limit")
            if not _has_fields(item, {"path", "size", "sha256", "chunks"}):
                raise ValueError("invalid file record")
            path = item["path"]
            if type(path) is not str or normalize_candidate_path(path) != path:
                raise ValueError("noncanonical path")
            if previous is not None and path <= previous:
                raise ValueError("files must be sorted and unique")
            previous = path
            size = _integer(item["size"], "size")
            sha = _digest(item["sha256"])
            refs = item["chunks"]
            expected = (size + chunk_size - 1) // chunk_size
            actual_bytes += size
            actual_chunks += expected
            if actual_bytes > total or actual_chunks > count or type(refs) is not list or len(refs) != expected:
                raise ValueError("inconsistent file size or chunk count")
            if lengths.setdefault(sha, size) != size or (size == 0 and sha != _EMPTY_DIGEST):
                raise ValueError("inconsistent file digest length")
            checked = []
            for index, ref in enumerate(refs):
                if index >= expected:
                    raise ValueError("inconsistent chunk count")
                ref = _digest(ref)
                length = min(chunk_size, size - index * chunk_size)
                if lengths.setdefault(ref, length) != length:
                    raise ValueError("inconsistent chunk digest length")
                checked.append(ref)
            if len(checked) != expected:
                raise ValueError("inconsistent chunk count")
            chunks = tuple(checked)
            if ((expected == 1 and sha != chunks[0])
                    or chunks_by_file.setdefault(sha, chunks) != chunks
                    or file_by_chunks.setdefault(chunks, sha) != sha):
                raise ValueError("inconsistent file digest")
            entries.append(_File(path, size, sha, chunks))
        if (actual_bytes != total or actual_chunks != count
                or find_candidate_path_collision([f.path for f in entries]) is not None
                or tree_sha256_from_digests({f.path: f.sha256 for f in entries}) != tree):
            raise ValueError("inconsistent manifest")
        return cls(chunk_size, tuple(entries), total, count, tree)
