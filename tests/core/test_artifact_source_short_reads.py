"""Short-read regressions for verified binary artifact sources."""

from collections.abc import Callable
import errno
from hashlib import sha256
from io import BytesIO
import json
import os
from pathlib import Path
from typing import Any

import pytest

from libreevolve.core import artifact_source_identity as identity


PAYLOAD = bytes(range(18)) + b"\xfe\xff"
RELATIVE_PATH = "fixtures/payload.bin"


def select_fixture(root: Path, data: bytes = PAYLOAD) -> identity.ArtifactSourceSelection:
    path = root / RELATIVE_PATH
    path.parent.mkdir()
    path.write_bytes(data)
    selected, skipped = identity.select_artifact_sources(root, [RELATIVE_PATH])
    assert skipped == []
    (selection,) = selected
    return selection


def portable_metadata(result: identity.ArtifactSourceReadResult) -> dict[str, Any]:
    metadata = result.to_metadata()
    assert metadata["path"] == RELATIVE_PATH
    encoded = json.dumps(metadata)
    assert json.loads(encoded) == metadata
    assert json.dumps(str(result.selection.root))[1:-1] not in encoded
    return metadata


def assert_verified(result: identity.ArtifactSourceReadResult, data: bytes) -> None:
    digest = sha256(data).hexdigest()
    assert result.ok
    assert result.status == identity.SOURCE_STATUS_VERIFIED
    assert result.data == data
    assert result.content_sha256 == digest
    checks = result.source_identity["checks"]
    assert checks["read_length_matches_size"] is True
    assert checks["size_within_budget"] is True
    assert checks["digest_matches"] is True
    metadata = portable_metadata(result)
    assert metadata["read_length"] == metadata["source_bytes"] == len(data)
    assert metadata["source_sha256"] == digest


def assert_discarded(
    result: identity.ArtifactSourceReadResult, status: str
) -> dict[str, Any]:
    assert result.status == status
    assert not result.ok
    assert result.data is None
    assert result.content_sha256 is None
    metadata = portable_metadata(result)
    assert "source_bytes" not in metadata
    assert "source_sha256" not in metadata
    return metadata["source_identity"]["checks"]


@pytest.fixture
def read_posix(monkeypatch: pytest.MonkeyPatch):
    if os.name != "posix" or not identity.platform_capabilities()["secure_relative_open"]:
        pytest.skip("anchored POSIX descriptor reads unavailable")
    native_read = os.read

    def run(
        selection: identity.ArtifactSourceSelection,
        *,
        max_bytes: int = len(PAYLOAD),
        read_chunk: Callable[[int, int], bytes] = native_read,
        expected_sha256: str | None = None,
    ) -> tuple[identity.ArtifactSourceReadResult, list[int]]:
        calls: list[tuple[int, int]] = []

        def short_read(fd: int, size: int) -> bytes:
            calls.append((fd, size))
            return read_chunk(fd, min(size, 3))

        with monkeypatch.context() as patch:
            patch.setattr(identity.os, "read", short_read)
            result = identity.read_selected_artifact(
                selection, max_bytes=max_bytes, expected_sha256=expected_sha256
            )
        assert len({fd for fd, _ in calls}) == 1
        return result, [size for _, size in calls]

    return run


@pytest.mark.parametrize("data", [PAYLOAD, b""], ids=["20-bytes", "empty"])
def test_posix_short_reads_verify_exact_budget(tmp_path, read_posix, data):
    selection = select_fixture(tmp_path, data)
    result, requests = read_posix(
        selection, max_bytes=len(data), expected_sha256=sha256(data).hexdigest()
    )

    assert_verified(result, data)
    assert requests == ([21, 18, 15, 12, 9, 6, 3, 1] if data else [1])


def test_posix_premature_eof_discards_partial_bytes(tmp_path, read_posix):
    selection = select_fixture(tmp_path)
    partial = BytesIO(PAYLOAD[:3])
    result, requests = read_posix(
        selection, read_chunk=lambda fd, size: partial.read(size)
    )

    checks = assert_discarded(result, identity.SOURCE_STATUS_IDENTITY_DRIFT)
    assert requests == [21, 18]
    assert result.read_length == 3
    assert checks["size_unchanged"] is True
    assert checks["read_length_matches_size"] is False


def test_posix_actual_truncation_discards_partial_bytes(tmp_path, read_posix):
    selection = select_fixture(tmp_path)
    native_read = os.read
    truncated = False

    def truncate_after_first_chunk(fd: int, size: int) -> bytes:
        nonlocal truncated
        chunk = native_read(fd, size)
        if not truncated:
            assert chunk == PAYLOAD[:3]
            with selection.path.open("r+b") as stream:
                stream.truncate(len(chunk))
            truncated = True
        return chunk

    result, requests = read_posix(selection, read_chunk=truncate_after_first_chunk)

    checks = assert_discarded(result, identity.SOURCE_STATUS_IDENTITY_DRIFT)
    assert requests == [21, 18]
    assert result.read_length == 3
    assert checks["size_unchanged"] is False
    assert checks["read_length_matches_size"] is True


def test_posix_read_error_discards_partial_bytes(tmp_path, read_posix):
    selection = select_fixture(tmp_path)
    native_read = os.read

    def fail_after_first_chunk(fd: int, size: int) -> bytes:
        if os.lseek(fd, 0, os.SEEK_CUR):
            raise OSError(errno.EIO, "fixture read failed", selection.path)
        return native_read(fd, size)

    result, requests = read_posix(selection, read_chunk=fail_after_first_chunk)

    checks = assert_discarded(result, identity.SOURCE_STATUS_READ_ERROR)
    assert requests == [21, 18]
    assert result.read_length == 3
    assert checks["read_succeeded"] is False
    assert result.source_identity["error"] == {"error_type": "OSError", "errno": errno.EIO}


def test_posix_reader_stops_at_budget_plus_one(tmp_path, read_posix):
    selection = select_fixture(tmp_path)
    expanded_read = BytesIO(PAYLOAD + b"more")
    result, requests = read_posix(
        selection, read_chunk=lambda fd, size: expanded_read.read(size)
    )

    checks = assert_discarded(result, identity.SOURCE_STATUS_IDENTITY_DRIFT)
    assert requests == [21, 18, 15, 12, 9, 6, 3]
    assert result.read_length == expanded_read.tell() == 21
    assert checks["size_within_budget"] is False


def test_windows_handle_short_reads_verify(tmp_path, monkeypatch):
    selection = select_fixture(tmp_path)
    root_handle, directory_handle, file_handle = object(), object(), object()
    handles = {
        selection.root: root_handle,
        selection.path.parent: directory_handle,
        selection.path: file_handle,
    }
    snapshots = {
        root_handle: selection.root_identity,
        directory_handle: selection.ancestor_identities[0][1],
        file_handle: selection.selection_identity,
    }
    paths = {
        root_handle: r"C:\candidate",
        directory_handle: r"C:\candidate\fixtures",
        file_handle: r"C:\candidate\fixtures\payload.bin",
    }
    stream = BytesIO(PAYLOAD)
    requests = []
    closed = []

    def short_read(handle: object, size: int) -> bytes:
        assert handle is file_handle
        requests.append(size)
        return stream.read(min(size, 3))

    monkeypatch.setattr(identity, "_WINDOWS_HANDLE_API_AVAILABLE", True)
    monkeypatch.setattr(identity, "_open_selected_source", identity._open_selected_source_windows)
    monkeypatch.setattr(identity, "_windows_open_path", lambda path, *, directory: handles[path])
    monkeypatch.setattr(identity, "_windows_handle_identity", snapshots.__getitem__)
    monkeypatch.setattr(identity, "_windows_final_path", paths.__getitem__)
    monkeypatch.setattr(identity, "_windows_path_is_reparse_point", lambda path: False)
    monkeypatch.setattr(identity, "_windows_read_handle", short_read)
    monkeypatch.setattr(identity, "_windows_close_handle", closed.append)

    result = identity.read_selected_artifact(
        selection, max_bytes=len(PAYLOAD), expected_sha256=sha256(PAYLOAD).hexdigest()
    )

    assert_verified(result, PAYLOAD)
    assert json.dumps(paths[root_handle])[1:-1] not in json.dumps(result.to_metadata())
    assert requests == [21, 18, 15, 12, 9, 6, 3, 1]
    assert closed == [file_handle, directory_handle, root_handle]
