from __future__ import annotations

import hashlib
from pathlib import Path

import pytest

from libreevolve.core import prompt_table_export as export


class FailingFile:
    """Delegate to a real temporary file, failing one selected operation."""

    def __init__(self, handle, stage, failure):
        self.handle = handle
        self.stage = stage
        self.failure = failure

    def __enter__(self):
        self.handle.__enter__()
        return self

    def __exit__(self, *args):
        return self.handle.__exit__(*args)

    def __getattr__(self, name):
        return getattr(self.handle, name)

    def write(self, payload):
        if self.stage == "write":
            self.handle.write(payload[: max(1, len(payload) // 2)])
            raise self.failure
        return self.handle.write(payload)

    def flush(self):
        if self.stage == "flush":
            raise self.failure
        return self.handle.flush()


def assert_destination_and_cleanup(target: Path, previous: bytes | None):
    if previous is None:
        assert not target.exists()
    else:
        assert target.read_bytes() == previous
    assert list(target.parent.iterdir()) == ([target] if previous is not None else [])


@pytest.mark.parametrize("previous", [None, b'{"old": true}\n'], ids=["new", "existing"])
@pytest.mark.parametrize("stage", ["create", "write", "flush", "fsync"])
def test_temporary_file_failures_preserve_destination(
    tmp_path, monkeypatch, previous, stage
):
    target = tmp_path / "prompt_table.jsonl"
    if previous is not None:
        target.write_bytes(previous)
    failure = OSError(f"injected {stage} failure")
    real_named_temporary_file = export.tempfile.NamedTemporaryFile
    parent_syncs = []

    def temporary_file(*args, **kwargs):
        if stage == "create":
            raise failure
        handle = real_named_temporary_file(*args, **kwargs)
        return FailingFile(handle, stage, failure)

    def fail_file_sync(fd):
        raise failure

    with monkeypatch.context() as patch:
        patch.setattr(export.tempfile, "NamedTemporaryFile", temporary_file)
        patch.setattr(export, "_fsync_parent_directory", parent_syncs.append)
        if stage == "fsync":
            patch.setattr(export.os, "fsync", fail_file_sync)
        with pytest.raises(export.AtomicJsonlExportError) as error:
            export.write_atomic_jsonl_records(target, [{"row": 1}])

    assert error.value.operation == "write_temp"
    assert error.value.artifact_name == target.name
    assert error.value.cause is failure
    assert error.value.__cause__ is failure
    assert parent_syncs == []
    assert_destination_and_cleanup(target, previous)


@pytest.mark.parametrize("previous", [None, b'{"old": true}\n'], ids=["new", "existing"])
def test_cancelled_write_cleans_up_and_retry_commits(tmp_path, monkeypatch, previous):
    target = tmp_path / "prompt_table.jsonl"
    if previous is not None:
        target.write_bytes(previous)
    cancelled = KeyboardInterrupt("write cancelled")
    real_named_temporary_file = export.tempfile.NamedTemporaryFile
    records = [{"row": 1}, {"row": "retry"}]

    def temporary_file(*args, **kwargs):
        return FailingFile(real_named_temporary_file(*args, **kwargs), "write", cancelled)

    with monkeypatch.context() as patch:
        patch.setattr(export.tempfile, "NamedTemporaryFile", temporary_file)
        with pytest.raises(KeyboardInterrupt) as error:
            export.write_atomic_jsonl_records(target, records)

    assert error.value is cancelled
    assert cancelled._libreevolve_artifact_finalization == {
        "artifact_name": target.name,
        "operation": "write_temp",
    }
    assert_destination_and_cleanup(target, previous)

    result = export.write_atomic_jsonl_records(target, records)
    payload = target.read_bytes()
    assert payload == b'{"row": 1}\n{"row": "retry"}\n'
    assert result == {
        "record_count": 2,
        "bytes": len(payload),
        "sha256": hashlib.sha256(payload).hexdigest(),
    }
    assert_destination_and_cleanup(target, payload)
