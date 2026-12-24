from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from libreevolve.core.jsonl import (
    StrictJsonlError,
    iter_quarantine_records,
    iter_strict_jsonl_objects,
)
from libreevolve.core import jsonl_writer as writer_module
from libreevolve.core.jsonl_writer import JsonlWriter, JsonlWriterError
from libreevolve.core.prompt_table_export import (
    AtomicJsonlExportError,
    CommittedJsonlPayloadMismatchError,
    write_atomic_jsonl_records,
)


@pytest.fixture
def coarse_journal_timestamps(monkeypatch):
    """Simulate a filesystem whose write metadata cannot move within one tick.

    Windows reports creation time as ``st_ctime`` (so writes never change it),
    and coarse timestamp clocks give same-tick writes identical mtimes. With
    ``_rewrite_with_same_metadata`` restoring the exact mtime, a same-size
    rewrite is metadata-identical on every platform, reproducing the
    stat-only stamp bug deterministically even on fine-grained Linux.
    """

    real_stat = writer_module._journal_stat
    births: dict[tuple[int, int], int] = {}

    def creation_time_stat(path):
        result = real_stat(path)
        if result is None:
            return None
        birth = births.setdefault(
            (result.st_dev, result.st_ino), result.st_ctime_ns
        )
        return SimpleNamespace(
            st_dev=result.st_dev,
            st_ino=result.st_ino,
            st_size=result.st_size,
            st_mtime_ns=result.st_mtime_ns,
            st_ctime_ns=birth,
        )

    monkeypatch.setattr(writer_module, "_journal_stat", creation_time_stat)
    # Every stamp in these tests is captured right after a write; pin the
    # racy window open so a stalled CI worker cannot make one look settled.
    monkeypatch.setattr(writer_module, "_RACY_STAMP_WINDOW_NS", 10**18)


def _rewrite_with_same_metadata(path: Path, payload: bytes) -> None:
    """Overwrite ``path`` in place keeping its size and exact timestamps."""

    before = os.stat(path)
    assert len(payload) == before.st_size
    path.write_bytes(payload)
    os.utime(path, ns=(before.st_atime_ns, before.st_mtime_ns))
    after = os.stat(path)
    assert (after.st_ino, after.st_size, after.st_mtime_ns) == (
        before.st_ino,
        before.st_size,
        before.st_mtime_ns,
    )


def test_writer_allocates_monotonic_unique_sequences_across_processes(tmp_path):
    path = tmp_path / "history.jsonl"
    repo_root = Path(__file__).resolve().parents[2]
    script = (
        "from pathlib import Path\n"
        "import sys\n"
        "from libreevolve.core.jsonl_writer import JsonlWriter\n"
        "path = Path(sys.argv[1])\n"
        "writer = sys.argv[2]\n"
        "for index in range(12):\n"
        "    JsonlWriter(path).append({'writer': writer, 'index': index}, "
        "operation_id=f'{writer}:{index}')\n"
    )
    processes: list[subprocess.Popen[str]] = []
    try:
        processes.extend(
            subprocess.Popen(
                [sys.executable, "-c", script, str(path), f"writer-{index}"],
                cwd=repo_root,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                env={**os.environ, "PYTHONPATH": str(repo_root)},
            )
            for index in range(4)
        )

        failures = []
        for process in processes:
            stdout, stderr = process.communicate(timeout=60)
            if process.returncode != 0:
                failures.append((process.returncode, stdout, stderr))
        assert failures == []
    finally:
        # Never leak a writer process if an assertion or timeout fires.
        for process in processes:
            if process.poll() is None:
                process.kill()
                process.communicate()

    rows = list(iter_strict_jsonl_objects(path, stream_name="history.jsonl"))
    assert len(rows) == 48
    assert {(row["writer"], row["index"]) for row in rows} == {
        (f"writer-{writer}", index)
        for writer in range(4)
        for index in range(12)
    }
    starts = [
        record
        for record in JsonlWriter(path).journal_records()
        if record["event"] == "transaction_started"
    ]
    assert [record["sequence"] for record in starts] == list(range(1, 49))
    assert len({record["transaction_id"] for record in starts}) == 48


def test_writer_retry_with_same_operation_id_is_idempotent(tmp_path):
    path = tmp_path / "history.jsonl"
    writer = JsonlWriter(path)

    first = writer.append({"id": "one"}, operation_id="stable-operation")
    second = writer.append({"id": "one"}, operation_id="stable-operation")

    assert second.sequence == first.sequence
    assert second.operation_id == first.operation_id
    assert list(iter_strict_jsonl_objects(path)) == [{"id": "one"}]
    assert [
        row["event"] for row in writer.journal_records()
    ] == ["transaction_started", "transaction_committed"]


def test_writer_rejects_operation_id_payload_reuse(tmp_path):
    path = tmp_path / "history.jsonl"
    writer = JsonlWriter(path)

    writer.append({"id": "one"}, operation_id="stable-operation")

    with pytest.raises(JsonlWriterError, match="different payload"):
        writer.append({"id": "two"}, operation_id="stable-operation")


def test_writer_rejects_empty_operation_id(tmp_path):
    with pytest.raises(ValueError, match="operation_id"):
        JsonlWriter(tmp_path / "history.jsonl").append({}, operation_id="")


def test_writer_encodes_windows_unsafe_operation_id_in_spool_name(tmp_path):
    path = tmp_path / "history.jsonl"
    JsonlWriter(path).append({"ok": True}, operation_id="stable:attempt-1")

    journal = path.with_name(".history.jsonl.transactions.jsonl").read_text(
        encoding="utf-8"
    )
    assert '"transaction_id": "stable:attempt-1"' in journal
    assert "stable:attempt-1.payload" not in journal
    assert ".payload" in journal


def test_writer_invalid_serialization_retry_uses_same_quarantine_operation(
    tmp_path,
):
    path = tmp_path / "history.jsonl"
    quarantine = tmp_path / "history_invalid.jsonl"
    record = {"bad": object()}

    for _ in range(2):
        with pytest.raises(StrictJsonlError):
            JsonlWriter(path, quarantine).append(
                record,
                operation_id="invalid-attempt:1",
            )

    diagnostics = list(iter_quarantine_records(quarantine))
    assert len(diagnostics) == 1
    journal = quarantine.with_name(
        ".history_invalid.jsonl.transactions.jsonl"
    ).read_text(encoding="utf-8")
    assert journal.count('"event": "transaction_started"') == 1


def test_writer_invalid_serialization_supports_self_quarantine(tmp_path):
    path = tmp_path / "self-quarantine.jsonl"

    with pytest.raises(StrictJsonlError):
        JsonlWriter(path, path).append(
            {"bad": object()},
            operation_id="self-quarantine:1",
        )

    diagnostics = list(iter_quarantine_records(path))
    assert len(diagnostics) == 1
    assert diagnostics[0]["transaction_id"] == "self-quarantine:1"


def test_writer_invalid_retry_is_stable_across_processes(tmp_path):
    path = tmp_path / "history.jsonl"
    quarantine = tmp_path / "history_invalid.jsonl"
    repo_root = Path(__file__).resolve().parents[2]
    script = """
from pathlib import Path
import sys
from libreevolve.core.jsonl import StrictJsonlError
from libreevolve.core.jsonl_writer import JsonlWriter
try:
    JsonlWriter(Path(sys.argv[1]), Path(sys.argv[2])).append(
        {"bad": object()},
        operation_id="cross-process-invalid:1",
    )
except StrictJsonlError:
    pass
"""
    for _ in range(2):
        completed = subprocess.run(
            [sys.executable, "-c", script, str(path), str(quarantine)],
            cwd=repo_root,
            timeout=60,
            env={**os.environ, "PYTHONPATH": str(repo_root)},
            check=False,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        assert completed.returncode == 0, completed.stderr

    assert len(list(iter_quarantine_records(quarantine))) == 1


def test_writer_incremental_index_does_not_reread_complete_journal(tmp_path, monkeypatch):
    path = tmp_path / "history.jsonl"
    writer = JsonlWriter(path)
    journal = path.with_name(".history.jsonl.transactions.jsonl")
    original = Path.read_bytes
    observed: list[int] = []

    def read_bytes(target):
        if Path(target) == journal:
            observed.append(1)
        return original(target)

    monkeypatch.setattr(Path, "read_bytes", read_bytes)
    for index in range(24):
        writer.append({"index": index}, operation_id=f"incremental-{index}")

    # The append path uses bounded anchor/tail reads. A full journal read is
    # reserved for explicit journal_records() inspection or index rebuild.
    assert observed == []


def test_writer_preserves_legacy_crlf_and_appends_explicit_lf(tmp_path):
    path = tmp_path / "history.jsonl"
    path.write_bytes(b'{"legacy": true}\r\n')

    JsonlWriter(path).append({"new": True}, operation_id="lf-after-crlf")

    assert path.read_bytes() == b'{"legacy": true}\r\n{"new": true}\n'


def test_writer_rebuilds_incremental_index_from_journal_after_restart(tmp_path):
    path = tmp_path / "history.jsonl"
    writer = JsonlWriter(path)
    writer.append({"index": 0}, operation_id="restart-0")
    index_path = path.with_name(
        ".history.jsonl.transactions.jsonl.index.sqlite3"
    )
    index_path.write_bytes(b"corrupt-sidecar")

    JsonlWriter(path).append({"index": 1}, operation_id="restart-1")

    starts = [
        record
        for record in JsonlWriter(path).journal_records()
        if record["event"] == "transaction_started"
    ]
    assert [record["sequence"] for record in starts] == [1, 2]
    assert list(iter_strict_jsonl_objects(path)) == [
        {"index": 0},
        {"index": 1},
    ]


def test_writer_rebuilds_incomplete_index_without_duplicate_sequence(tmp_path):
    path = tmp_path / "history.jsonl"
    writer = JsonlWriter(path)
    for index in range(3):
        writer.append({"index": index}, operation_id=f"incomplete-{index}")
    index_path = path.with_name(
        ".history.jsonl.transactions.jsonl.index.sqlite3"
    )
    connection = sqlite3.connect(index_path)
    connection.execute(
        "DELETE FROM operations WHERE transaction_id = ?", ("incomplete-2",)
    )
    connection.commit()
    connection.close()

    retry = JsonlWriter(path).append(
        {"index": 2}, operation_id="incomplete-2"
    )

    assert retry.sequence == 3
    starts = [
        record
        for record in JsonlWriter(path).journal_records()
        if record["event"] == "transaction_started"
    ]
    assert [record["sequence"] for record in starts] == [1, 2, 3]


def test_writer_rejects_middle_mutation_of_indexed_retry(
    tmp_path, coarse_journal_timestamps
):
    path = tmp_path / "history.jsonl"
    writer = JsonlWriter(path)
    padding = "x" * 900
    for index in range(36):
        writer.append(
            {"index": index, "padding": padding},
            operation_id=f"op-{index}",
        )

    journal = path.with_name(".history.jsonl.transactions.jsonl")
    journal_bytes = journal.read_bytes()
    assert len(journal_bytes) > 8_192
    assert b'"transaction_id": "op-10"' in journal_bytes
    _rewrite_with_same_metadata(
        journal,
        journal_bytes.replace(
            b'"transaction_id": "op-10"',
            b'"transaction_id": "zz-10"',
            1,
        ),
    )

    with pytest.raises(JsonlWriterError, match="JSONL writer journal"):
        JsonlWriter(path).append(
            {"index": 10, "padding": padding},
            operation_id="op-10",
        )

    with pytest.raises(JsonlWriterError, match="JSONL writer journal"):
        JsonlWriter(path).append(
            {"index": 36, "padding": padding},
            operation_id="after-middle-mutation",
        )


def test_writer_rejects_middle_mutation_of_committed_terminal(
    tmp_path, coarse_journal_timestamps
):
    path = tmp_path / "history.jsonl"
    writer = JsonlWriter(path)
    padding = "x" * 900
    for index in range(36):
        writer.append(
            {"index": index, "padding": padding},
            operation_id=f"op-{index}",
        )

    journal = path.with_name(".history.jsonl.transactions.jsonl")
    journal_bytes = journal.read_bytes()
    assert len(journal_bytes) > 8_192
    lines = journal_bytes.splitlines(keepends=True)
    target_index = next(
        index
        for index, line in enumerate(lines)
        if (
            b'"event": "transaction_committed"' in line
            and b'"transaction_id": "op-10"' in line
        )
    )
    assert b'"sequence": 11' in lines[target_index]
    lines[target_index] = lines[target_index].replace(
        b'"sequence": 11',
        b'"sequence": 12',
        1,
    )
    _rewrite_with_same_metadata(journal, b"".join(lines))

    with pytest.raises(JsonlWriterError, match="terminal sequence"):
        JsonlWriter(path).append(
            {"index": 36, "padding": padding},
            operation_id="after-terminal-mutation",
        )

    with pytest.raises(JsonlWriterError, match="terminal sequence"):
        JsonlWriter(path).append(
            {"index": 10, "padding": padding},
            operation_id="op-10",
        )


def test_writer_rejects_identical_duplicate_transaction_start(tmp_path):
    path = tmp_path / "history.jsonl"
    writer = JsonlWriter(path)
    writer.append({"index": 0}, operation_id="duplicate-start")
    journal = path.with_name(".history.jsonl.transactions.jsonl")
    journal_bytes = journal.read_bytes()
    first_start = next(
        line
        for line in journal_bytes.splitlines(keepends=True)
        if b'"event": "transaction_started"' in line
    )
    journal.write_bytes(journal_bytes + first_start)

    with pytest.raises(JsonlWriterError, match="duplicate JSONL writer transaction start"):
        JsonlWriter(path).append({"index": 1}, operation_id="after-duplicate-start")

    assert list(iter_strict_jsonl_objects(path)) == [{"index": 0}]


def test_writer_rejects_terminal_sequence_mismatch_from_journal_tail(tmp_path):
    path = tmp_path / "history.jsonl"
    JsonlWriter(path).append({"index": 0}, operation_id="terminal-sequence")
    journal = path.with_name(".history.jsonl.transactions.jsonl")
    with journal.open("a", encoding="utf-8", newline="") as handle:
        handle.write(
            json.dumps(
                {
                    "schema": "libreevolve.jsonl_writer.v1",
                    "event": "transaction_committed",
                    "transaction_id": "terminal-sequence",
                    "sequence": 999,
                }
            )
            + "\n"
        )

    with pytest.raises(JsonlWriterError, match="terminal sequence"):
        JsonlWriter(path).append({"index": 1}, operation_id="after-terminal")


def test_writer_fails_closed_when_indexed_journal_is_shortened(tmp_path):
    path = tmp_path / "history.jsonl"
    JsonlWriter(path).append({"index": 0}, operation_id="shortened")
    journal = path.with_name(".history.jsonl.transactions.jsonl")
    payload = journal.read_bytes()
    journal.write_bytes(payload[: len(payload) // 2])

    with pytest.raises(JsonlWriterError, match="shorter than"):
        JsonlWriter(path).append({"index": 1}, operation_id="after-shortened")


def test_writer_journal_does_not_copy_accepted_record_payload(tmp_path):
    path = tmp_path / "history.jsonl"
    marker = "accepted-payload-marker-not-for-journal"

    JsonlWriter(path).append(
        {"metadata": {"api_key": marker}, "value": "accepted"},
        operation_id="payload-redaction",
    )

    journal = path.with_name(".history.jsonl.transactions.jsonl").read_text(
        encoding="utf-8"
    )
    assert marker not in journal
    assert ".payload" in journal
    assert "payload-redaction.payload" not in journal
    assert not list(path.with_name(".history.jsonl.pending").glob("*"))


def test_writer_quarantine_journal_applies_retention_redaction(tmp_path):
    path = tmp_path / "history.jsonl"
    quarantine = tmp_path / "history_invalid.jsonl"
    marker = "api_key=synthetic-retention-fixture-value"

    with pytest.raises(StrictJsonlError):
        JsonlWriter(path, quarantine).append(
            {"bad": object(), "metadata": {"api_key": marker}},
        )

    journal = quarantine.with_name(
        ".history_invalid.jsonl.transactions.jsonl"
    ).read_text(encoding="utf-8")
    assert marker not in journal
    assert "[REDACTED]" in journal
    assert list(iter_quarantine_records(quarantine))


@pytest.mark.parametrize("retention_mode", ("full", "redacted", "hash_only", "off"))
def test_writer_repairs_torn_final_records_with_paired_quarantine(
    tmp_path, retention_mode
):
    path = tmp_path / "history.jsonl"
    quarantine = tmp_path / "history_invalid.jsonl"
    accepted_prefix = b'{"id":"prior"}\n'
    quarantine_prefix = b'{"previous": true}\n'
    path.write_bytes(accepted_prefix + b'{"id":"torn"')
    quarantine.write_bytes(quarantine_prefix)

    result = JsonlWriter(
        path,
        quarantine,
        quarantine_snapshot_retention_mode=retention_mode,
    ).repair_torn_final_records()

    assert result["status"] == "repaired"
    assert isinstance(result["operation_id"], str)
    assert result["repaired_paths"] == [str(path), str(quarantine)]
    assert result["quarantine_path"] == str(quarantine)
    assert result["recovered_transactions"] == 0
    assert path.read_bytes() == accepted_prefix
    quarantine_lines = quarantine.read_bytes().splitlines()
    assert quarantine_lines[0] == quarantine_prefix.rstrip(b"\n")
    assert len(quarantine_lines) == 2
    diagnostic = json.loads(quarantine_lines[1])
    assert diagnostic["event"] == "jsonl_torn_final_record_repaired"
    assert diagnostic["transaction_id"] == result["operation_id"]
    assert diagnostic["fragment_retention"]["retention_mode"] == retention_mode
    if retention_mode in {"hash_only", "off"}:
        assert "fragment_preview" not in diagnostic

    journal_records = JsonlWriter(path, quarantine).journal_records()
    assert [row["event"] for row in journal_records] == [
        "transaction_started",
        "transaction_committed",
    ]
    assert journal_records[0]["operation"] == "repair"

    before_retry = quarantine.read_bytes()
    retry = JsonlWriter(
        path,
        quarantine,
        quarantine_snapshot_retention_mode=retention_mode,
    ).repair_torn_final_records()
    assert retry["status"] == "unchanged"
    assert retry["operation_id"] is None
    assert retry["repaired_paths"] == []
    assert quarantine.read_bytes() == before_retry


@pytest.mark.parametrize("retention_mode", ("full", "redacted", "hash_only", "off"))
def test_writer_repairs_torn_accepted_stream_without_explicit_quarantine(
    tmp_path, retention_mode
):
    path = tmp_path / "history.jsonl"
    quarantine = tmp_path / "history_invalid.jsonl"
    accepted_prefix = b'{"id":"prior"}\n'
    path.write_bytes(accepted_prefix + b'{"id":"torn"')

    result = JsonlWriter(
        path,
        quarantine_snapshot_retention_mode=retention_mode,
    ).repair_torn_final_records()

    assert result["status"] == "repaired"
    assert result["quarantine_path"] == str(quarantine)
    assert result["repaired_paths"] == [str(path), str(quarantine)]
    assert path.read_bytes() == accepted_prefix
    assert list(iter_strict_jsonl_objects(path)) == [{"id": "prior"}]

    diagnostics = list(iter_quarantine_records(quarantine))
    assert len(diagnostics) == 1
    diagnostic = diagnostics[0]
    assert diagnostic["event"] == "jsonl_torn_final_record_repaired"
    assert diagnostic["fragment_retention"]["retention_mode"] == retention_mode
    if retention_mode in {"hash_only", "off"}:
        assert "fragment_preview" not in diagnostic
    assert not any(
        row.get("event") == "jsonl_torn_final_record_repaired"
        for row in iter_strict_jsonl_objects(path)
    )

    before_retry = quarantine.read_bytes()
    retry = JsonlWriter(
        path,
        quarantine_snapshot_retention_mode=retention_mode,
    ).repair_torn_final_records()
    assert retry["status"] == "unchanged"
    assert retry["operation_id"] is None
    assert quarantine.read_bytes() == before_retry


def test_writer_default_quarantine_path_for_non_jsonl_stream_is_distinct(tmp_path):
    path = tmp_path / "history.stream"
    quarantine = tmp_path / "history.stream.invalid.jsonl"
    path.write_bytes(b'{"id":"prior"}\n{"id":"torn"')

    result = JsonlWriter(path).repair_torn_final_records()

    assert result["quarantine_path"] == str(quarantine)
    assert path.read_bytes() == b'{"id":"prior"}\n'
    assert len(list(iter_quarantine_records(quarantine))) == 1


@pytest.mark.parametrize("retention_mode", ("full", "redacted", "hash_only", "off"))
def test_writer_repairs_torn_quarantine_in_place_without_synthetic_acceptance(
    tmp_path, retention_mode
):
    path = tmp_path / "history_invalid.jsonl"
    prefix = b'{"previous": true}\n'
    path.write_bytes(prefix + b'{"event":"torn"')

    result = JsonlWriter(
        path,
        path,
        quarantine_snapshot_retention_mode=retention_mode,
    ).repair_torn_final_records()

    assert result["status"] == "repaired"
    assert result["repaired_paths"] == [str(path)]
    lines = path.read_bytes().splitlines()
    assert lines[0] == prefix.rstrip(b"\n")
    assert len(lines) == 2
    diagnostic = json.loads(lines[1])
    assert diagnostic["event"] == "jsonl_torn_final_record_repaired"
    assert diagnostic["transaction_id"] == result["operation_id"]
    assert diagnostic["fragment_retention"]["retention_mode"] == retention_mode
    assert JsonlWriter(
        path,
        path,
        quarantine_snapshot_retention_mode=retention_mode,
    ).repair_torn_final_records()["status"] == "unchanged"


def test_writer_rechecks_owned_append_stamp_before_indexing(
    tmp_path, monkeypatch, coarse_journal_timestamps
):
    path = tmp_path / "history.jsonl"
    padding = "x" * 900
    writer = JsonlWriter(path)
    for index in range(36):
        writer.append(
            {"index": index, "padding": padding},
            operation_id=f"op-{index}",
        )

    journal = path.with_name(".history.jsonl.transactions.jsonl")
    original_ensure = JsonlWriter._ensure_index_locked
    injected = False

    def mutate_before_index(
        self,
        *,
        allow_expected_append=False,
        expected_change_stamp=None,
    ):
        nonlocal injected
        if allow_expected_append and not injected:
            payload = journal.read_bytes()
            assert b'"transaction_id": "op-10"' in payload
            _rewrite_with_same_metadata(
                journal,
                payload.replace(
                    b'"transaction_id": "op-10"',
                    b'"transaction_id": "zz-10"',
                    1,
                ),
            )
            injected = True
        return original_ensure(
            self,
            allow_expected_append=allow_expected_append,
            expected_change_stamp=expected_change_stamp,
        )

    monkeypatch.setattr(JsonlWriter, "_ensure_index_locked", mutate_before_index)
    with pytest.raises(JsonlWriterError, match="JSONL writer journal"):
        writer.append(
            {"index": 36, "padding": padding},
            operation_id="after-stamp-race",
        )
    assert injected is True


def test_stat_only_stamp_misses_same_metadata_rewrite(
    tmp_path, monkeypatch, coarse_journal_timestamps
):
    """Negative control: the simulation reproduces the stat-only bug."""

    journal = tmp_path / "journal.jsonl"
    journal.write_bytes(b'{"id": "op-10"}\n')

    monkeypatch.setattr(writer_module, "_RACY_STAMP_WINDOW_NS", 0)
    stat_only = writer_module._journal_change_stamp(journal)
    assert writer_module._STAMP_DIGEST_PREFIX not in stat_only
    monkeypatch.setattr(writer_module, "_RACY_STAMP_WINDOW_NS", 10**18)
    racy = writer_module._journal_change_stamp(journal)
    assert racy.startswith(stat_only + ":" + writer_module._STAMP_DIGEST_PREFIX)

    _rewrite_with_same_metadata(journal, b'{"id": "zz-10"}\n')

    assert writer_module._journal_change_stamp_matches(journal, stat_only)
    assert not writer_module._journal_change_stamp_matches(journal, racy)


def test_settled_stamp_skips_content_digest(tmp_path, monkeypatch):
    journal = tmp_path / "journal.jsonl"
    journal.write_bytes(b'{"id": "op-1"}\n')
    settled_ns = 1_000_000_000_000_000_000
    os.utime(journal, ns=(settled_ns, settled_ns))
    monkeypatch.setattr(writer_module.time, "time_ns", lambda: settled_ns * 2)

    def unexpected_digest(path, size):
        raise AssertionError("settled stamps must not read journal content")

    monkeypatch.setattr(writer_module, "_journal_content_digest", unexpected_digest)
    stamp = writer_module._journal_change_stamp(journal)
    assert writer_module._STAMP_DIGEST_PREFIX not in stamp
    assert writer_module._journal_change_stamp_matches(journal, stamp)


def test_racy_stamp_detects_rewrite_even_after_clock_settles(
    tmp_path, monkeypatch, coarse_journal_timestamps
):
    journal = tmp_path / "journal.jsonl"
    journal.write_bytes(b'{"id": "op-1"}\n')
    racy = writer_module._journal_change_stamp(journal)
    _rewrite_with_same_metadata(journal, b'{"id": "op-2"}\n')
    monkeypatch.setattr(writer_module, "_RACY_STAMP_WINDOW_NS", 0)

    assert not writer_module._journal_change_stamp_matches(journal, racy)


def test_racy_stamp_tracks_missing_journal(tmp_path):
    journal = tmp_path / "journal.jsonl"
    assert writer_module._journal_change_stamp(journal) == "missing"
    assert writer_module._journal_change_stamp_matches(journal, "missing")
    assert not writer_module._journal_change_stamp_matches(journal, None)
    journal.write_bytes(b"{}\n")
    assert not writer_module._journal_change_stamp_matches(journal, "missing")


def test_racy_content_digest_is_bounded_for_large_journals(tmp_path, monkeypatch):
    monkeypatch.setattr(writer_module, "_RACY_DIGEST_MAX_BYTES", 64)
    monkeypatch.setattr(writer_module, "_RACY_DIGEST_CHUNK_BYTES", 7)
    journal = tmp_path / "journal.jsonl"
    original = bytes(range(256))
    journal.write_bytes(original)
    reads: list[int] = []
    real_open = Path.open

    class CountingHandle:
        def __init__(self, handle):
            self._handle = handle

        def __enter__(self):
            return self

        def __exit__(self, *exc_info):
            self._handle.close()

        def seek(self, offset):
            return self._handle.seek(offset)

        def read(self, size=-1):
            chunk = self._handle.read(size)
            reads.append(len(chunk))
            return chunk

    def counting_open(self, *args, **kwargs):
        return CountingHandle(real_open(self, *args, **kwargs))

    monkeypatch.setattr(Path, "open", counting_open)
    digest = writer_module._journal_content_digest(journal, len(original))
    assert sum(reads) == 64
    assert max(reads) <= 7
    monkeypatch.setattr(Path, "open", real_open)

    def digest_with(position: int) -> str:
        mutated = bytearray(original)
        mutated[position] ^= 0xFF
        journal.write_bytes(bytes(mutated))
        return writer_module._journal_content_digest(journal, len(original))

    assert digest_with(0) != digest
    assert digest_with(255) != digest
    # Bytes outside the bounded head/tail budget rely on the stat stamp.
    assert digest_with(128) == digest
    journal.write_bytes(original[:200])
    assert writer_module._journal_content_digest(journal, len(original)) != digest


@pytest.mark.parametrize(
    "crash_mode,exit_code",
    (
        ("after_start", 91),
        ("after_repair", 92),
        ("after_quarantine", 93),
        ("after_commit", 94),
    ),
)
def test_writer_repairs_torn_final_records_across_crash_boundaries(
    tmp_path, crash_mode, exit_code
):
    path = tmp_path / "history.jsonl"
    quarantine = tmp_path / "history_invalid.jsonl"
    accepted_prefix = b'{"id":"prior"}\n'
    quarantine_prefix = b'{"previous": true}\n'
    path.write_bytes(accepted_prefix + b'{"id":"torn"')
    quarantine.write_bytes(quarantine_prefix)
    repo_root = Path(__file__).resolve().parents[2]
    script = r'''
from pathlib import Path
import os
import sys

from libreevolve.core.jsonl_writer import JsonlWriter

path = Path(sys.argv[1])
quarantine = Path(sys.argv[2])
mode = sys.argv[3]

if mode == "after_start":
    def crash(self, start, *, initial):
        os._exit(91)
    JsonlWriter._apply_transaction = crash
elif mode == "after_repair":
    original = JsonlWriter._apply_repair_initial
    def crash(self, step, operation_id):
        original(self, step, operation_id)
        os._exit(92)
    JsonlWriter._apply_repair_initial = crash
elif mode == "after_quarantine":
    original = JsonlWriter._append_diagnostic_idempotent
    def crash(self, line):
        original(self, line)
        os._exit(93)
    JsonlWriter._append_diagnostic_idempotent = crash
elif mode == "after_commit":
    original = JsonlWriter._append_journal
    def crash(self, record):
        result = original(self, record)
        if record.get("event") == "transaction_committed":
            os._exit(94)
        return result
    JsonlWriter._append_journal = crash

JsonlWriter(path, quarantine).repair_torn_final_records()
'''
    crashed = subprocess.run(
        [
            sys.executable,
            "-c",
            script,
            str(path),
            str(quarantine),
            crash_mode,
        ],
        cwd=repo_root,
        timeout=60,
        env={**os.environ, "PYTHONPATH": str(repo_root)},
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    assert crashed.returncode == exit_code, crashed.stderr

    result = JsonlWriter(path, quarantine).repair_torn_final_records()
    assert result["status"] == "unchanged"
    assert result["recovered_transactions"] == (
        0 if crash_mode == "after_commit" else 1
    )
    assert path.read_bytes() == accepted_prefix
    lines = quarantine.read_bytes().splitlines()
    assert lines[0] == quarantine_prefix.rstrip(b"\n")
    assert len(lines) == 2
    assert json.loads(lines[1])["event"] == "jsonl_torn_final_record_repaired"
    records = JsonlWriter(path, quarantine).journal_records()
    assert [row["event"] for row in records] == [
        "transaction_started",
        "transaction_committed",
    ]


@pytest.mark.parametrize(
    "crash_mode",
    ("after_start", "after_repair", "after_quarantine", "after_append"),
)
def test_writer_recovers_crash_at_transaction_boundaries(tmp_path, crash_mode):
    path = tmp_path / "history.jsonl"
    quarantine = tmp_path / "history_invalid.jsonl"
    path.write_bytes(b'{"id":"prior"}\n{"id":"torn"')
    repo_root = Path(__file__).resolve().parents[2]
    script = r'''
from pathlib import Path
import os
import sys

from libreevolve.core.jsonl_writer import JsonlWriter
import libreevolve.core.jsonl_writer as writer_module

path = Path(sys.argv[1])
quarantine = Path(sys.argv[2])
mode = sys.argv[3]

if mode == "after_start":
    def crash(self, start, *, initial):
        os._exit(91)
    JsonlWriter._apply_transaction = crash
elif mode == "after_repair":
    def crash(self, step, operation_id):
        writer_module._truncate_file(self.path, step["prefix_bytes"])
        os._exit(92)
    JsonlWriter._apply_repair_initial = crash
elif mode == "after_quarantine":
    def crash(self, line, base):
        os._exit(93)
    JsonlWriter._append_accepted_idempotent = crash
elif mode == "after_append":
    original = JsonlWriter._append_journal
    def crash(self, record):
        if record.get("event") == "transaction_committed":
            os._exit(94)
        return original(self, record)
    JsonlWriter._append_journal = crash

JsonlWriter(path, quarantine).append(
    {"id": "pending", "mode": mode},
    operation_id=f"pending-{mode}",
)
'''
    crashed = subprocess.run(
        [sys.executable, "-c", script, str(path), str(quarantine), crash_mode],
        cwd=repo_root,
        timeout=60,
        env={**os.environ, "PYTHONPATH": str(repo_root)},
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    assert crashed.returncode == {
        "after_start": 91,
        "after_repair": 92,
        "after_quarantine": 93,
        "after_append": 94,
    }[crash_mode], crashed.stderr

    writer = JsonlWriter(path, quarantine)
    result = writer.append(
        {"id": "after", "mode": crash_mode},
        operation_id=f"after-{crash_mode}",
    )

    rows = list(iter_strict_jsonl_objects(path))
    assert rows == [
        {"id": "prior"},
        {"id": "pending", "mode": crash_mode},
        {"id": "after", "mode": crash_mode},
    ]
    diagnostics = list(iter_quarantine_records(quarantine))
    assert len(diagnostics) == 1
    assert diagnostics[0]["event"] == "jsonl_torn_final_record_repaired"
    assert not list(path.with_name(".history.jsonl.pending").glob("*"))
    assert result.sequence == 2
    starts = [
        row
        for row in writer.journal_records()
        if row["event"] == "transaction_started"
    ]
    assert [row["sequence"] for row in starts] == [1, 2]
    assert len({row["transaction_id"] for row in starts}) == 2



@pytest.mark.parametrize("operation_id", ["original", "new-operation"])
@pytest.mark.parametrize("remove_index", [False, True])
def test_custom_journal_rejects_different_stream_owner(tmp_path, operation_id, remove_index):
    journal = tmp_path / "shared.transactions.jsonl"
    first = JsonlWriter(tmp_path / "first.jsonl", transaction_path=journal)
    first.append({"value": 1}, operation_id="original")
    if remove_index:
        first.index_path.unlink()
    before = journal.read_bytes(), first.path.read_bytes()
    second = JsonlWriter(tmp_path / "second.jsonl", transaction_path=journal)

    with pytest.raises(JsonlWriterError, match="stream owner mismatch"):
        second.append({"value": 1}, operation_id=operation_id)

    assert not second.path.exists()
    assert (journal.read_bytes(), first.path.read_bytes()) == before
    assert first.append({"value": 1}, operation_id="original").sequence == 1


@pytest.mark.parametrize("pending", [False, True])
def test_journal_rejects_quarantine_target_change_before_replay(tmp_path, monkeypatch, pending):
    path = tmp_path / "history.jsonl"
    original_quarantine = tmp_path / "original_invalid.jsonl"
    alternate_quarantine = tmp_path / "alternate_invalid.jsonl"
    writer = JsonlWriter(path, original_quarantine)
    if pending:
        def fail_after_start(self, start, *, initial):
            raise RuntimeError("injected before applying transaction")
        with monkeypatch.context() as patch:
            patch.setattr(JsonlWriter, "_apply_transaction", fail_after_start)
            with pytest.raises(RuntimeError, match="injected"):
                writer.append({"value": 1}, operation_id="original")
    else:
        writer.append({"value": 1}, operation_id="original")
    journal_before = writer.transaction_path.read_bytes()
    accepted_before = path.read_bytes() if path.exists() else None
    other = JsonlWriter(path, alternate_quarantine)

    with pytest.raises(JsonlWriterError, match="quarantine owner mismatch"):
        other.append({"value": 1}, operation_id="original")

    assert writer.transaction_path.read_bytes() == journal_before
    assert (path.read_bytes() if path.exists() else None) == accepted_before
    assert not alternate_quarantine.exists()
    assert writer.append({"value": 1}, operation_id="original").sequence == 1
    assert list(iter_strict_jsonl_objects(path)) == [{"value": 1}]


def test_custom_journal_wrong_owner_cannot_repair_torn_tail(tmp_path):
    journal = tmp_path / "shared.transactions.jsonl"
    owner = JsonlWriter(tmp_path / "owner.jsonl", transaction_path=journal)
    owner.append({"value": 1}, operation_id="original")
    with journal.open("ab") as handle:
        handle.write(b'{"torn":')
    before = journal.read_bytes()
    other = JsonlWriter(tmp_path / "other.jsonl", transaction_path=journal)
    with pytest.raises(JsonlWriterError, match="stream owner mismatch"):
        other.recover()
    assert journal.read_bytes() == before
    assert not other.path.exists()


@pytest.mark.parametrize("tail", [b'{"torn":', b'{"complete": true}', b'not-json\n'])
def test_journal_inspection_preserves_invalid_bytes_and_creates_no_sidecars(tmp_path, tail):
    from libreevolve.core.jsonl_writer import iter_jsonl_writer_records

    path = tmp_path / "history.jsonl"
    writer = JsonlWriter(path)
    writer.transaction_path.write_bytes(tail)
    before = {p.name: p.read_bytes() for p in tmp_path.iterdir()}
    with pytest.raises(JsonlWriterError):
        list(iter_jsonl_writer_records(path))
    assert {p.name: p.read_bytes() for p in tmp_path.iterdir()} == before


def test_journal_inspection_missing_path_does_not_create_directories(tmp_path):
    from libreevolve.core.jsonl_writer import iter_jsonl_writer_records

    path = tmp_path / "missing" / "nested" / "history.jsonl"
    assert list(iter_jsonl_writer_records(path)) == []
    assert list(tmp_path.iterdir()) == []


def test_journal_inspection_preserves_committed_prefix_and_torn_tail(tmp_path):
    from libreevolve.core.jsonl_writer import iter_jsonl_writer_records

    path = tmp_path / "history.jsonl"
    writer = JsonlWriter(path)
    writer.append({"value": 1}, operation_id="original")
    with writer.transaction_path.open("ab") as handle:
        handle.write(b'{"torn":')
    before = writer.transaction_path.read_bytes()
    with pytest.raises(JsonlWriterError, match="unterminated"):
        list(iter_jsonl_writer_records(path))
    assert writer.transaction_path.read_bytes() == before
    writer.recover()
    assert len(list(iter_jsonl_writer_records(path))) == 2
    assert list(iter_strict_jsonl_objects(path)) == [{"value": 1}]


def test_wrong_stream_pending_recovery_preserves_owner_spool(tmp_path, monkeypatch):
    journal = tmp_path / "shared.transactions.jsonl"
    owner = JsonlWriter(tmp_path / "owner.jsonl", transaction_path=journal)

    def fail_after_start(self, start, *, initial):
        raise RuntimeError("injected before applying transaction")

    with monkeypatch.context() as patch:
        patch.setattr(JsonlWriter, "_apply_transaction", fail_after_start)
        with pytest.raises(RuntimeError, match="injected"):
            owner.append({"value": 1}, operation_id="pending")
    before = {p.name: p.read_bytes() for p in owner.spool_directory.iterdir()}
    assert before
    other = JsonlWriter(tmp_path / "other.jsonl", transaction_path=journal)
    with pytest.raises(JsonlWriterError, match="stream owner mismatch"):
        other.recover()
    assert {p.name: p.read_bytes() for p in owner.spool_directory.iterdir()} == before
    assert not other.path.exists()
    assert owner.recover().recovered_transactions == 1
    assert list(iter_strict_jsonl_objects(owner.path)) == [{"value": 1}]
    assert list(owner.spool_directory.iterdir()) == []


def test_valid_journal_inspection_does_not_recreate_deleted_sidecars(tmp_path):
    from libreevolve.core.jsonl_writer import iter_jsonl_writer_records

    path = tmp_path / "history.jsonl"
    writer = JsonlWriter(path)
    writer.append({"value": 1}, operation_id="original")
    writer.index_path.unlink()
    for lock in tmp_path.glob("*.lock"):
        lock.unlink()
    before = {p.name: p.read_bytes() for p in tmp_path.iterdir() if p.is_file()}
    assert len(list(iter_jsonl_writer_records(path))) == 2
    assert {p.name: p.read_bytes() for p in tmp_path.iterdir() if p.is_file()} == before


def test_journal_inspection_rejects_invalid_middle_without_mutation(tmp_path):
    from libreevolve.core.jsonl_writer import iter_jsonl_writer_records

    path = tmp_path / "history.jsonl"
    writer = JsonlWriter(path)
    writer.append({"value": 1}, operation_id="original")
    start, terminal = writer.transaction_path.read_bytes().splitlines(keepends=True)
    before = start + b'not-json\n' + terminal
    writer.transaction_path.write_bytes(before)
    with pytest.raises(JsonlWriterError, match="invalid JSONL writer journal at line 2"):
        list(iter_jsonl_writer_records(path))
    assert writer.transaction_path.read_bytes() == before


def test_readonly_inspection_fails_closed_during_interrupted_concurrent_append(tmp_path):
    import threading
    from libreevolve.core.jsonl_writer import iter_jsonl_writer_records

    path = tmp_path / "history.jsonl"
    writer = JsonlWriter(path)
    writer.append({"value": 1}, operation_id="original")
    original = writer.transaction_path.read_bytes()
    started = threading.Event()
    finish = threading.Event()
    errors = []

    def interrupted_append():
        try:
            with writer.transaction_path.open("ab") as handle:
                handle.write(b'{"pending":')
                handle.flush()
                started.set()
                if not finish.wait(timeout=5):
                    raise AssertionError("inspection did not finish")
        except BaseException as exc:
            errors.append(exc)

    thread = threading.Thread(target=interrupted_append)
    thread.start()
    try:
        assert started.wait(timeout=5)
        with pytest.raises(JsonlWriterError, match="unterminated"):
            list(iter_jsonl_writer_records(path))
        assert writer.transaction_path.read_bytes() == original + b'{"pending":'
    finally:
        finish.set()
        thread.join(timeout=5)
    assert not thread.is_alive()
    assert errors == []


@pytest.mark.parametrize("remove_index", [False, True])
def test_wrong_quarantine_cannot_repair_pending_journal_tail(tmp_path, monkeypatch, remove_index):
    owner = JsonlWriter(tmp_path / "history.jsonl", tmp_path / "owner_invalid.jsonl")

    def fail_after_start(self, start, *, initial):
        raise RuntimeError("injected before apply")

    with monkeypatch.context() as patch:
        patch.setattr(JsonlWriter, "_apply_transaction", fail_after_start)
        with pytest.raises(RuntimeError, match="injected"):
            owner.append({"value": 1}, operation_id="pending")
    with owner.transaction_path.open("ab") as handle:
        handle.write(b'{"torn":')
    if remove_index:
        owner.index_path.unlink()
    before = owner.transaction_path.read_bytes()
    wrong = JsonlWriter(owner.path, tmp_path / "wrong_invalid.jsonl")
    with pytest.raises(JsonlWriterError, match="quarantine owner mismatch"):
        wrong.recover()
    assert owner.transaction_path.read_bytes() == before
    assert not owner.path.exists()
    assert not wrong.quarantine_path.exists()
    owner.recover()
    assert list(iter_strict_jsonl_objects(owner.path)) == [{"value": 1}]


@pytest.mark.parametrize("remove_index", [False, True])
def test_wrong_quarantine_committed_retry_cannot_repair_journal_tail(tmp_path, remove_index):
    owner = JsonlWriter(tmp_path / "history.jsonl", tmp_path / "owner_invalid.jsonl")
    owner.append({"value": 1}, operation_id="committed")
    with owner.transaction_path.open("ab") as handle:
        handle.write(b'{"torn":')
    if remove_index:
        owner.index_path.unlink()
    before = owner.transaction_path.read_bytes()
    accepted = owner.path.read_bytes()
    wrong = JsonlWriter(owner.path, tmp_path / "wrong_invalid.jsonl")
    with pytest.raises(JsonlWriterError, match="quarantine owner mismatch"):
        wrong.append({"value": 1}, operation_id="committed")
    assert owner.transaction_path.read_bytes() == before
    assert owner.path.read_bytes() == accepted
    assert not wrong.quarantine_path.exists()
    owner.append({"value": 1}, operation_id="committed")
    assert owner.path.read_bytes() == accepted
    # A new operation may legitimately change the historical quarantine target.
    with owner.transaction_path.open("ab") as handle:
        handle.write(b'{"torn":')
    wrong.append({"value": 2}, operation_id="new")
    assert list(iter_strict_jsonl_objects(owner.path)) == [{"value": 1}, {"value": 2}]


@pytest.mark.parametrize("action", ["append", "repair", "recover"])
@pytest.mark.parametrize("index_state", ["missing", "corrupt", "valid"])
def test_foreign_stream_rejected_before_opening_index(tmp_path, action, index_state):
    journal = tmp_path / "shared.transactions.jsonl"
    owner = JsonlWriter(tmp_path / "owner.jsonl", transaction_path=journal)
    owner.append({"value": 1}, operation_id="original")
    if index_state == "missing":
        owner.index_path.unlink()
    elif index_state == "corrupt":
        owner.index_path.write_bytes(b"synthetic corrupt index")
    index_before = owner.index_path.read_bytes() if owner.index_path.exists() else None
    journal_before = journal.read_bytes()
    accepted_before = owner.path.read_bytes()
    foreign = JsonlWriter(tmp_path / "foreign.jsonl", transaction_path=journal)

    with pytest.raises(JsonlWriterError, match="stream owner mismatch"):
        if action == "append":
            foreign.append({"value": 2}, operation_id="foreign-operation")
        elif action == "repair":
            foreign.repair_torn_final_records()
        else:
            foreign.recover()

    assert (owner.index_path.read_bytes() if owner.index_path.exists() else None) == index_before
    assert journal.read_bytes() == journal_before
    assert owner.path.read_bytes() == accepted_before
    assert not foreign.path.exists()
    # Rejecting a foreign writer must not prevent the legitimate owner from
    # rebuilding its own missing/corrupt index and replaying idempotently.
    assert owner.append({"value": 1}, operation_id="original").sequence == 1
    assert owner.path.read_bytes() == accepted_before


def test_writer_opens_every_text_append_with_explicit_lf(tmp_path, monkeypatch):
    """Journal and stream appends must not translate ``\\n`` to CRLF.

    Byte offsets and digests are computed over LF-terminated UTF-8; on Windows
    a default text-mode handle would write CRLF.  Asserting the ``newline``
    argument keeps that contract testable on every platform.
    """

    calls: list[tuple[str, str, object]] = []
    real_open = open

    def recording_open(path, mode="r", *args, **kwargs):
        if "a" in mode:
            calls.append((Path(path).name, mode, kwargs.get("newline", None)))
        return real_open(path, mode, *args, **kwargs)

    monkeypatch.setattr(writer_module, "open", recording_open, raising=False)
    path = tmp_path / "history.jsonl"
    quarantine = tmp_path / "history_invalid.jsonl"
    path.write_bytes(b'{"id": "prior"}\n{"id": "torn"')

    writer = JsonlWriter(path, quarantine)
    writer.append({"id": "lf"}, operation_id="lf:1")
    with pytest.raises(StrictJsonlError):
        writer.append({"bad": object()}, operation_id="lf:bad")

    names = {name for name, _, _ in calls}
    assert {
        "history.jsonl",
        "history_invalid.jsonl",
        ".history.jsonl.transactions.jsonl",
        ".history_invalid.jsonl.transactions.jsonl",
    } <= names
    assert all(newline == "" for _, _, newline in calls)
    assert b"\r" not in path.read_bytes()


def test_writer_sequences_stay_monotonic_after_torn_tail_recovery(tmp_path):
    path = tmp_path / "history.jsonl"
    quarantine = tmp_path / "history_invalid.jsonl"
    writer = JsonlWriter(path, quarantine)
    first = writer.append({"index": 0}, operation_id="mono:0")
    with path.open("ab") as handle:
        handle.write(b'{"index": "torn')

    second = JsonlWriter(path, quarantine).append({"index": 1}, operation_id="mono:1")
    retry = JsonlWriter(path, quarantine).append({"index": 1}, operation_id="mono:1")

    # The torn-tail repair is journaled inside the next append transaction,
    # so it consumes no extra sequence and a retry reuses the committed one.
    assert (first.sequence, second.sequence) == (1, 2)
    assert retry.sequence == second.sequence
    assert list(iter_strict_jsonl_objects(path)) == [{"index": 0}, {"index": 1}]
    diagnostics = list(iter_quarantine_records(quarantine))
    assert [row["event"] for row in diagnostics] == [
        "jsonl_torn_final_record_repaired"
    ]
    records = JsonlWriter(path, quarantine).journal_records()
    starts = [row for row in records if row["event"] == "transaction_started"]
    assert [row["sequence"] for row in starts] == [1, 2]
    assert starts[1]["repair_steps"]
    assert [row["sequence"] for row in records if row["event"] == "transaction_committed"] == [1, 2]


def test_atomic_export_commits_rows_and_reports_digest(tmp_path):
    target = tmp_path / "prompt_table.jsonl"
    target.write_text("stale\n", encoding="utf-8")

    result = write_atomic_jsonl_records(target, [{"row": 1}, {"row": 2}])

    payload = b'{"row": 1}\n{"row": 2}\n'
    assert target.read_bytes() == payload
    assert result == {
        "record_count": 2,
        "bytes": len(payload),
        "sha256": hashlib.sha256(payload).hexdigest(),
    }
    assert list(tmp_path.glob(f".{target.name}.*.tmp")) == []


def test_atomic_export_zero_rows_commits_zero_bytes(tmp_path):
    target = tmp_path / "nested" / "prompt_table.jsonl"

    result = write_atomic_jsonl_records(target, [])

    assert target.read_bytes() == b""
    assert result == {
        "record_count": 0,
        "bytes": 0,
        "sha256": hashlib.sha256(b"").hexdigest(),
    }


def test_atomic_export_serialization_failure_leaves_destination(tmp_path):
    target = tmp_path / "prompt_table.jsonl"
    target.write_bytes(b'{"old": true}\n')

    with pytest.raises(AtomicJsonlExportError) as error:
        write_atomic_jsonl_records(target, [{"bad": float("nan")}])

    assert error.value.operation == "serialize"
    assert target.read_bytes() == b'{"old": true}\n'
    assert list(tmp_path.glob(f".{target.name}.*.tmp")) == []


def test_atomic_export_replace_failure_preserves_destination(tmp_path, monkeypatch):
    target = tmp_path / "prompt_table.jsonl"
    target.write_text("old\n", encoding="utf-8")
    leaked = "credential-like-cause-text"

    def fail_replace(source, destination):
        raise OSError(leaked)

    monkeypatch.setattr("libreevolve.core.prompt_table_export.os.replace", fail_replace)
    with pytest.raises(AtomicJsonlExportError) as error:
        write_atomic_jsonl_records(target, [{"row": 1}])

    assert error.value.operation == "commit"
    assert error.value.artifact_name == target.name
    assert leaked not in str(error.value)
    assert target.read_text(encoding="utf-8") == "old\n"
    assert list(tmp_path.glob(f".{target.name}.*.tmp")) == []


def test_atomic_export_parent_fsync_io_failure_is_not_silently_accepted(
    tmp_path, monkeypatch
):
    target = tmp_path / "prompt_table.jsonl"

    def fail_parent_fsync(path):
        raise OSError("parent directory I/O failure")

    monkeypatch.setattr(
        "libreevolve.core.prompt_table_export._fsync_parent_directory",
        fail_parent_fsync,
    )
    with pytest.raises(AtomicJsonlExportError) as error:
        write_atomic_jsonl_records(target, [{"row": 1}])

    assert error.value.operation == "commit"
    assert target.read_bytes() == b'{"row": 1}\n'
    assert list(tmp_path.glob(f".{target.name}.*.tmp")) == []


@pytest.mark.parametrize(
    "errno_name",
    ("EINVAL", "EACCES"),
)
def test_atomic_export_tolerates_unsupported_directory_fsync(
    tmp_path, monkeypatch, errno_name
):
    """Directory fsync is best effort where the platform cannot open dirs.

    ``EINVAL`` is tolerated everywhere; ``EACCES`` only on Windows, where
    ``os.open`` on a directory is rejected even though the file write is
    durable.  Simulating both keeps the policy checked on POSIX CI too.
    """

    import errno
    from libreevolve.core import prompt_table_export as export_module

    target = tmp_path / "prompt_table.jsonl"
    real_open = export_module.os.open

    def directory_open(path, flags, *args, **kwargs):
        if Path(path) == tmp_path:
            raise OSError(getattr(errno, errno_name), "directory open")
        return real_open(path, flags, *args, **kwargs)

    monkeypatch.setattr(export_module.os, "open", directory_open)
    if errno_name == "EACCES" and os.name != "nt":
        with pytest.raises(AtomicJsonlExportError) as error:
            write_atomic_jsonl_records(target, [{"row": 1}])
        assert error.value.operation == "commit"
    else:
        result = write_atomic_jsonl_records(target, [{"row": 1}])
        assert result["record_count"] == 1
    assert target.read_bytes() == b'{"row": 1}\n'


def test_atomic_export_rejects_changed_committed_payload(tmp_path, monkeypatch):
    target = tmp_path / "prompt_table.jsonl"
    original_read_bytes = Path.read_bytes
    read_count = 0

    def changed_read_bytes(path):
        nonlocal read_count
        if path == target:
            read_count += 1
            if read_count == 1:
                return b'{"row": 99}\n'
        return original_read_bytes(path)

    monkeypatch.setattr(Path, "read_bytes", changed_read_bytes)
    with pytest.raises(AtomicJsonlExportError) as error:
        write_atomic_jsonl_records(target, [{"row": 1}])

    assert error.value.operation == "verify"
    cause = error.value.cause
    assert isinstance(cause, CommittedJsonlPayloadMismatchError)
    assert cause.committed_bytes == len(b'{"row": 99}\n')
    assert cause.expected_sha256 == hashlib.sha256(b'{"row": 1}\n').hexdigest()
    assert cause.committed_sha256 == hashlib.sha256(b'{"row": 99}\n').hexdigest()
    assert list(tmp_path.glob(f".{target.name}.*.tmp")) == []


def test_atomic_export_preserves_cancellation_and_cleanup_context(
    tmp_path, monkeypatch
):
    target = tmp_path / "prompt_table.jsonl"
    original_unlink = Path.unlink

    def fail_replace(source, destination):
        raise OSError("replace failed")

    def fail_cleanup(path, *args, **kwargs):
        if path.name.startswith(f".{target.name}."):
            raise KeyboardInterrupt("cleanup cancelled")
        return original_unlink(path, *args, **kwargs)

    monkeypatch.setattr("libreevolve.core.prompt_table_export.os.replace", fail_replace)
    monkeypatch.setattr(Path, "unlink", fail_cleanup)
    with pytest.raises(AtomicJsonlExportError) as error:
        write_atomic_jsonl_records(target, [{"row": 1}])

    assert error.value.cause.args == ("replace failed",)
    cleanup = getattr(error.value, "_libreevolve_artifact_cleanup_exception")
    assert isinstance(cleanup, KeyboardInterrupt)
    monkeypatch.undo()
    for leftover in tmp_path.glob(f".{target.name}.*.tmp"):
        leftover.unlink()

    cancelled = KeyboardInterrupt("cancelled")
    monkeypatch.setattr(
        "libreevolve.core.prompt_table_export.os.fsync",
        lambda fd: (_ for _ in ()).throw(cancelled),
    )
    with pytest.raises(KeyboardInterrupt) as cancellation:
        write_atomic_jsonl_records(target, [{"row": 1}])
    assert cancellation.value is cancelled
    context = getattr(cancellation.value, "_libreevolve_artifact_finalization")
    assert context == {"artifact_name": target.name, "operation": "write_temp"}
    assert not target.exists()
    assert list(tmp_path.glob(f".{target.name}.*.tmp")) == []
