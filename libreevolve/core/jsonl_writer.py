"""Cooperative, crash-recoverable coordination for shared JSONL streams.

The public JSONL readers intentionally continue to consume the accepted stream
itself.  A :class:`JsonlWriter` adds a small per-stream write-ahead journal and
an ephemeral payload spool beside that stream.  The journal contains hashes,
lengths, operation identities, and redacted quarantine diagnostics; accepted
record bytes live only in the spool until the accepted append is committed.

This is a local/cooperative durability contract.  The advisory locks protect
processes that use this module on the same host.  A new operation validates
unexpected journal changes observed before it starts, and an append rechecks
the filesystem change stamp captured after its own durable line write before
advancing the index.  A process that edits the journal while ignoring the
advisory lock can still race between those checks; that non-cooperative actor
is outside this contract.  The locks do not provide a distributed-filesystem
lease or protection from a hostile writer.
"""

from __future__ import annotations

import hashlib
import os
import re
import sqlite3
import time
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterable

from libreevolve.core import jsonl as _jsonl
from libreevolve.core import jsonl_storage as _storage


JSONL_WRITER_SCHEMA = "libreevolve.jsonl_writer.v1"
_STARTED = "transaction_started"
_COMMITTED = "transaction_committed"
_ABORTED = "transaction_aborted"
_OPERATION_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}$")
_MEMORY_ADDRESS = re.compile(r"0x[0-9a-fA-F]+")
# Capture the process's real durability primitives at import so coordinator
# metadata (journal, spool, directory fsyncs) stays durable even when a test or
# caller patches ``libreevolve.core.jsonl.os.fsync`` to inject failures.  The
# accepted-stream and quarantine appends resolve ``jsonl.os.fsync`` at call
# time instead, so that injected fault stays observable at the stream boundary.
_DURABLE_FSYNC = os.fsync
_DURABLE_OPEN = os.open
_DURABLE_CLOSE = os.close
# Filesystem timestamps are only as precise as the kernel or volume clock that
# produces them: FAT keeps 2 s mtimes, HFS+ 1 s, and Linux, macOS and Windows
# all stamp writes from a coarse tick. A journal change stamp captured within
# this window of the journal's own mtime/ctime is "racy": a later same-size
# rewrite could keep identical metadata, so such stamps carry a content digest.
_RACY_STAMP_WINDOW_NS = 2_000_000_000
# The racy content digest covers the whole journal up to this size. Larger
# journals digest only this many leading and trailing bytes, so the check stays
# bounded; changes past that region still need the stat stamp to move.
_RACY_DIGEST_MAX_BYTES = 32 * 1024 * 1024
_RACY_DIGEST_CHUNK_BYTES = 1024 * 1024
_STAMP_DIGEST_PREFIX = "sha256="


class JsonlWriterError(_jsonl.StrictJsonlError):
    """Raised when a journal cannot be validated or safely recovered."""


@dataclass(frozen=True)
class JsonlAppendResult:
    """Durable identity assigned to one accepted or quarantine operation."""

    operation_id: str
    sequence: int
    stream_path: Path
    quarantine_path: Path | None
    record_sha256: str
    recovered_transactions: int = 0


@dataclass(frozen=True)
class JsonlRecoveryResult:
    """Summary of restart work performed while opening a writer."""

    recovered_transactions: int
    repaired_journal: bool
    committed_sequences: tuple[int, ...]


class JsonlWriter:
    """Coordinate local JSONL appends with sequence and WAL semantics.

    ``path`` remains the accepted stream and is never decorated with a
    sequence field.  This preserves all existing stream schemas and reader
    APIs.  Semantic ordering is recorded in ``transaction_path`` and exposed
    through :class:`JsonlAppendResult` and :meth:`journal_records`.

    A caller that may retry an operation after a process crash should provide
    a stable ``operation_id`` to :meth:`append`; retrying a call with a new
    identity is intentionally treated as a new accepted event.
    """

    def __init__(
        self,
        path: Path,
        quarantine_path: Path | None = None,
        *,
        transaction_path: Path | None = None,
        quarantine_snapshot_retention_mode: str = "redacted",
    ) -> None:
        self.path = Path(path)
        self.quarantine_path = (
            Path(quarantine_path) if quarantine_path is not None else None
        )
        default_transaction_path = self.path.with_name(
            f".{self.path.name}.transactions.jsonl"
        )
        self.transaction_path = (
            Path(transaction_path) if transaction_path else default_transaction_path
        )
        self._custom_transaction_path = transaction_path is not None
        # SQLite is an incremental companion index for the append-only JSONL
        # journal.  The journal remains the recoverable source of truth; the
        # index lets ordinary appends inspect only the newly appended journal
        # tail instead of replaying every historical event.
        self.index_path = self.transaction_path.with_name(
            f"{self.transaction_path.name}.index.sqlite3"
        )
        self.spool_directory = self.path.with_name(f".{self.path.name}.pending")
        self._index_connection: sqlite3.Connection | None = None
        self._index_schema_ready = False
        self.retention_mode = _jsonl._validate_quarantine_retention_mode(
            quarantine_snapshot_retention_mode
        )

    def append(
        self,
        record: dict[str, Any],
        *,
        operation_id: str | None = None,
    ) -> JsonlAppendResult:
        """Append one strict record and return its durable sequence identity."""

        try:
            line = _jsonl.strict_json_dumps(record)
        except (TypeError, ValueError) as exc:
            if self.quarantine_path is not None:
                JsonlWriter(
                    self.quarantine_path,
                    quarantine_snapshot_retention_mode=self.retention_mode,
                ).append_quarantine_diagnostic(
                    _rejected_record_diagnostic(record, exc, self.retention_mode),
                    operation_id=operation_id,
                )
            raise _jsonl.StrictJsonlError(
                f"Could not serialize strict JSONL record for {self.path}: "
                f"{_jsonl._json_error_message(record, exc)}"
            ) from exc
        return self._append_line(line, operation_id=operation_id)

    def append_quarantine_diagnostic(
        self,
        diagnostic: dict[str, Any],
        *,
        operation_id: str | None = None,
    ) -> JsonlAppendResult:
        """Append an already-redacted quarantine diagnostic transactionally."""

        operation_id = _normalise_operation_id(operation_id)
        diagnostic = dict(diagnostic)
        diagnostic.setdefault("transaction_id", operation_id)
        identity_sha256 = _diagnostic_identity(diagnostic)
        line = _jsonl.strict_json_text_for_path(diagnostic, self.path)
        return self._append_line(
            line,
            operation_id=operation_id,
            accepted=False,
            identity_sha256=identity_sha256,
        )

    def recover(self) -> JsonlRecoveryResult:
        """Replay pending transactions and return restart evidence."""

        _jsonl._ensure_parent_directory(self.path, "strict JSONL file")
        with _jsonl._locked_jsonl_paths(*self._lock_paths()):
            return self._recover_locked(include_committed_sequences=True)

    def repair_torn_final_records(self) -> dict[str, Any]:
        """Repair explicitly authorized torn stream tails transactionally.

        The accepted stream is never populated with the discarded fragment.
        When a distinct quarantine stream is configured, repair diagnostics are
        appended there. If ``quarantine_path`` was omitted, this method uses
        the conventional distinct sibling (``*_invalid.jsonl`` for a
        ``.jsonl`` stream and ``.invalid.jsonl`` for other names). A
        quarantine-only writer may explicitly self-pair its stream so its own
        torn diagnostic tail can be repaired in place.
        """

        # An omitted quarantine path is different from an explicit
        # self-paired quarantine stream. Keep accepted repair evidence out of
        # the accepted stream by creating the conventional sibling only for
        # this repair operation. A fresh writer preserves this object's
        # ordinary append semantics while sharing its journal and spool paths
        # for crash recovery.
        if self.quarantine_path is None:
            return JsonlWriter(
                self.path,
                _default_quarantine_path(self.path),
                transaction_path=(
                    self.transaction_path if self._custom_transaction_path else None
                ),
                quarantine_snapshot_retention_mode=self.retention_mode,
            ).repair_torn_final_records()

        _jsonl._ensure_parent_directory(self.path, "strict JSONL file")
        _jsonl._ensure_parent_directory(
            self.transaction_path,
            "JSONL writer journal",
        )
        if self.quarantine_path is not None:
            _jsonl._ensure_parent_directory(
                self.quarantine_path,
                "strict JSONL quarantine file",
            )
        with _jsonl._locked_jsonl_paths(*self._lock_paths()):
            self._assert_journal_stream_owner()
            connection = self._open_index_locked()
            self._index_connection = connection
            completed = False
            try:
                _validate_complete_rows_before_repair(self.path)
                if self.quarantine_path != self.path:
                    _validate_complete_rows_before_repair(self.quarantine_path)
                recovery = self._recover_locked()
                operation_id = _normalise_operation_id(
                    f"repair-{uuid.uuid4().hex}"
                )
                accepted_before = _file_state(self.path)
                quarantine_before = (
                    _file_state(self.quarantine_path)
                    if self.quarantine_path is not None
                    else None
                )
                repair_steps = self._build_repair_steps(
                    operation_id,
                    accepted_before,
                    quarantine_before,
                )
                if not repair_steps:
                    completed = True
                    return {
                        "status": "unchanged",
                        "operation_id": None,
                        "repaired_paths": [],
                        "quarantine_path": (
                            str(self.quarantine_path)
                            if self.quarantine_path is not None
                            else None
                        ),
                        "recovered_transactions": recovery.recovered_transactions,
                    }

                sequence = self._next_sequence_locked()
                start = self._build_repair_start_record(
                    operation_id=operation_id,
                    sequence=sequence,
                    accepted_before=accepted_before,
                    quarantine_before=quarantine_before,
                    repair_steps=repair_steps,
                )
                self._append_journal(start)
                self._apply_transaction(start, initial=True)
                self._append_journal(
                    {
                        "schema": JSONL_WRITER_SCHEMA,
                        "event": _COMMITTED,
                        "transaction_id": operation_id,
                        "sequence": sequence,
                    }
                )
                completed = True
                return {
                    "status": "repaired",
                    **next(
                        (
                            {"preserved_bytes": step["prefix_bytes"],
                             "fragment_bytes": step["fragment_bytes"]}
                            for step in repair_steps if step["target"] == "accepted"
                        ),
                        {},
                    ),
                    "operation_id": operation_id,
                    "repaired_paths": self._repair_result_paths(repair_steps),
                    "quarantine_path": (
                        str(self.quarantine_path)
                        if self.quarantine_path is not None
                        else None
                    ),
                    "recovered_transactions": recovery.recovered_transactions,
                }
            finally:
                if connection is not None and self._index_connection is connection:
                    try:
                        if completed:
                            connection.commit()
                            _fsync_directory(self.index_path.parent)
                        else:
                            connection.rollback()
                    except BaseException:
                        try:
                            connection.rollback()
                        except sqlite3.Error:
                            pass
                        raise
                    finally:
                        self._index_connection = None
                        connection.close()

    def journal_records(self) -> list[dict[str, Any]]:
        """Inspect a journal without repairing it or creating sidecar files.

        This is a read-only snapshot, not a lock-held transaction. A concurrent
        incomplete append fails closed; callers may retry after the writer
        finishes. Recovery remains an explicit writer operation.
        """

        records, _ = self._read_journal_locked()
        return records

    def _append_line(
        self,
        line: str,
        *,
        operation_id: str | None,
        accepted: bool = True,
        identity_sha256: str | None = None,
    ) -> JsonlAppendResult:
        operation_id = _normalise_operation_id(operation_id)
        line_bytes = (line + "\n").encode("utf-8")
        record_sha256 = _sha256(line_bytes)
        identity_sha256 = identity_sha256 or record_sha256
        _jsonl._ensure_parent_directory(self.path, "strict JSONL file")
        _jsonl._ensure_parent_directory(
            self.transaction_path,
            "JSONL writer journal",
        )
        if self.quarantine_path is not None:
            _jsonl._ensure_parent_directory(
                self.quarantine_path,
                "strict JSONL quarantine file",
            )
        with _jsonl._locked_jsonl_paths(*self._lock_paths()):
            self._assert_journal_stream_owner()
            self._assert_replay_owner_before_torn_journal_repair(operation_id)
            connection = self._open_index_locked()
            self._index_connection = connection
            completed = False
            try:
                recovery = self._recover_locked()
                existing = self._operation_record_locked(operation_id)
                if existing is not None:
                    self._assert_transaction_owner(existing["start"], quarantine=True)
                    _assert_operation_replay_matches(
                        existing,
                        record_sha256=record_sha256,
                        identity_sha256=identity_sha256,
                        accepted=accepted,
                        operation_id=operation_id,
                    )
                    if existing["state"] == _COMMITTED:
                        completed = True
                        return JsonlAppendResult(
                            operation_id=operation_id,
                            sequence=existing["start"]["sequence"],
                            stream_path=self.path,
                            quarantine_path=self.quarantine_path,
                            record_sha256=existing["start"].get(
                                "record_sha256", record_sha256
                            ),
                            recovered_transactions=recovery.recovered_transactions,
                        )
                    if existing["state"] == _ABORTED:
                        raise JsonlWriterError(
                            f"operation_id {operation_id!r} was previously aborted"
                        )
                    # ``_recover_locked`` normally committed this row.  Retaining
                    # this guard turns a malformed journal into a fail-closed error.
                    raise JsonlWriterError(
                        f"operation_id {operation_id!r} remains pending after recovery"
                    )

                sequence = self._next_sequence_locked()
                spool_path: Path | None = None
                if accepted:
                    spool_path = self._write_payload_spool(operation_id, line_bytes)
                start = self._build_start_record(
                    operation_id=operation_id,
                    sequence=sequence,
                    line=line,
                    line_bytes=line_bytes,
                    spool_path=spool_path,
                    accepted=accepted,
                    identity_sha256=identity_sha256,
                )
                self._append_journal(start)
                # Leave the start record pending when an append/repair boundary
                # raises.  The next cooperative opener can distinguish an
                # already-complete line from a torn/absent line and finish the
                # transaction idempotently.  A process crash has the same state.
                try:
                    self._apply_transaction(start, initial=True)
                    self._append_journal(
                        {
                            "schema": JSONL_WRITER_SCHEMA,
                            "event": _COMMITTED,
                            "transaction_id": operation_id,
                            "sequence": sequence,
                        }
                    )
                finally:
                    if spool_path is not None and self._is_committed(operation_id):
                        _unlink_quietly(spool_path)
                result = JsonlAppendResult(
                    operation_id=operation_id,
                    sequence=sequence,
                    stream_path=self.path,
                    quarantine_path=self.quarantine_path,
                    record_sha256=record_sha256,
                    recovered_transactions=recovery.recovered_transactions,
                )
                completed = True
                return result
            finally:
                if connection is not None and self._index_connection is connection:
                    try:
                        if completed:
                            connection.commit()
                            _fsync_directory(self.index_path.parent)
                        else:
                            connection.rollback()
                    except BaseException:
                        try:
                            connection.rollback()
                        except sqlite3.Error:
                            pass
                        raise
                    finally:
                        self._index_connection = None
                        connection.close()

    def _build_start_record(
        self,
        *,
        operation_id: str,
        sequence: int,
        line: str,
        line_bytes: bytes,
        spool_path: Path | None,
        accepted: bool,
        identity_sha256: str,
    ) -> dict[str, Any]:
        accepted_before = _file_state(self.path)
        quarantine_before = (
            _file_state(self.quarantine_path)
            if self.quarantine_path is not None
            else None
        )
        repair_steps = self._build_repair_steps(
            operation_id,
            accepted_before,
            quarantine_before,
        )
        accepted_base = _predicted_accepted_base(
            accepted_before,
            repair_steps,
            self.path,
        )
        quarantine_lines = [
            {
                "sha256": _sha256((step["diagnostic_line"] + "\n").encode()),
                "bytes": len((step["diagnostic_line"] + "\n").encode()),
                "line": step["diagnostic_line"],
            }
            for step in repair_steps
            if step["destination"] == "quarantine"
        ]
        if not accepted:
            quarantine_lines.append(
                {
                    "sha256": _sha256(line_bytes),
                    "bytes": len(line_bytes),
                    "line": line,
                }
            )
        record: dict[str, Any] = {
            "schema": JSONL_WRITER_SCHEMA,
            "event": _STARTED,
            "transaction_id": operation_id,
            "sequence": sequence,
            "operation": "append" if accepted else "quarantine",
            "stream_path_sha256": _path_sha256(self.path),
            "quarantine_path_sha256": (
                _path_sha256(self.quarantine_path)
                if self.quarantine_path is not None
                else None
            ),
            "record_sha256": _sha256(line_bytes),
            "identity_sha256": identity_sha256,
            "record_bytes": len(line_bytes),
            "payload_file": spool_path.name if spool_path is not None else None,
            "payload_sha256": _sha256(line_bytes) if spool_path is not None else None,
            "accepted_before": accepted_before,
            "accepted_base": accepted_base,
            "quarantine_before": quarantine_before,
            "repair_steps": repair_steps,
            "quarantine_lines": quarantine_lines,
        }
        _jsonl.strict_json_text_for_path(record, self.transaction_path)
        return record

    def _build_repair_start_record(
        self,
        *,
        operation_id: str,
        sequence: int,
        accepted_before: dict[str, Any] | None,
        quarantine_before: dict[str, Any] | None,
        repair_steps: list[dict[str, Any]],
    ) -> dict[str, Any]:
        """Build a journal start row for a repair-only transaction."""

        quarantine_lines = [
            {
                "sha256": _sha256((step["diagnostic_line"] + "\n").encode()),
                "bytes": len((step["diagnostic_line"] + "\n").encode()),
                "line": step["diagnostic_line"],
            }
            for step in repair_steps
            if step["destination"] == "quarantine"
        ]
        identity_sha256 = _sha256(
            _jsonl.strict_json_dumps(repair_steps).encode("utf-8")
        )
        record: dict[str, Any] = {
            "schema": JSONL_WRITER_SCHEMA,
            "event": _STARTED,
            "transaction_id": operation_id,
            "sequence": sequence,
            "operation": "repair",
            "stream_path_sha256": _path_sha256(self.path),
            "quarantine_path_sha256": (
                _path_sha256(self.quarantine_path)
                if self.quarantine_path is not None
                else None
            ),
            "record_sha256": _sha256(b""),
            "identity_sha256": identity_sha256,
            "record_bytes": 0,
            "payload_file": None,
            "payload_sha256": None,
            "accepted_before": accepted_before,
            "accepted_base": _predicted_accepted_base(
                accepted_before or {"bytes": 0, "sha256": _sha256(b"")},
                repair_steps,
                self.path,
            ),
            "quarantine_before": quarantine_before,
            "repair_steps": repair_steps,
            "quarantine_lines": quarantine_lines,
        }
        _jsonl.strict_json_text_for_path(record, self.transaction_path)
        return record

    def _build_repair_steps(
        self,
        operation_id: str,
        accepted_before: dict[str, Any],
        quarantine_before: dict[str, Any] | None,
    ) -> list[dict[str, Any]]:
        steps: list[dict[str, Any]] = []
        if (
            self.quarantine_path is not None
            and _same_path(self.path, self.quarantine_path)
        ):
            if _is_torn(self.path):
                steps.append(
                    _repair_step(
                        self.path,
                        "quarantine",
                        self.path,
                        "quarantine",
                        self.retention_mode,
                        operation_id,
                    )
                )
            return steps
        # Repairing the quarantine stream first prevents a later accepted
        # repair diagnostic from being swallowed by quarantine truncation.
        if self.quarantine_path is not None and _is_torn(self.quarantine_path):
            steps.append(
                _repair_step(
                    self.quarantine_path,
                    "quarantine",
                    self.quarantine_path,
                    "quarantine",
                    self.retention_mode,
                    operation_id,
                )
            )
        if _is_torn(self.path):
            destination = self.quarantine_path or self.path
            destination_role = "quarantine" if self.quarantine_path else "accepted"
            steps.append(
                _repair_step(
                    self.path,
                    "accepted",
                    destination,
                    destination_role,
                    self.retention_mode,
                    operation_id,
                )
            )
        return steps

    def _repair_result_paths(self, steps: list[dict[str, Any]]) -> list[str]:
        paths: list[Path] = []
        role_paths = {
            "accepted": self.path,
            "quarantine": self.quarantine_path,
        }
        for step in steps:
            for role in (step["target"], step["destination"]):
                path = role_paths.get(role)
                if path is not None and path not in paths:
                    paths.append(path)
        return [str(path) for path in paths]

    def _apply_transaction(self, start: dict[str, Any], *, initial: bool) -> None:
        for step in start["repair_steps"]:
            if initial:
                self._apply_repair_initial(step, start["transaction_id"])
            else:
                self._apply_repair_recovery(step)
        for item in start["quarantine_lines"]:
            self._append_diagnostic_idempotent(item["line"])
        if start["operation"] == "append":
            payload_file = start.get("payload_file")
            if not isinstance(payload_file, str):
                raise JsonlWriterError("append transaction is missing payload_file")
            payload_path = self.spool_directory / payload_file
            try:
                payload = payload_path.read_bytes()
            except OSError as exc:
                raise JsonlWriterError(
                    f"append transaction payload is unavailable: {payload_file}"
                ) from exc
            if _sha256(payload) != start["payload_sha256"]:
                raise JsonlWriterError(
                    f"append transaction payload hash mismatch: {payload_file}"
                )
            line = payload.decode("utf-8")[:-1]
            self._append_accepted_idempotent(line, start["accepted_base"])
        for directory in {
            self.path.parent,
            self.quarantine_path.parent if self.quarantine_path is not None else None,
        }:
            if directory is not None:
                _fsync_directory(directory)

    def _apply_repair_initial(self, step: dict[str, Any], operation_id: str) -> None:
        # ``operation_id`` is already embedded in the journaled
        # ``diagnostic_line``; it is accepted here so crash-injection tests and
        # subclasses observe the same boundary as the recovery path.
        del operation_id
        if step["target"] == "accepted":
            target = self.path
        else:
            target = self.quarantine_path
        if target is None:
            raise JsonlWriterError("repair target is not configured")
        current = _read_bytes(target)
        if not _state_matches(current, step["before"]):
            raise JsonlWriterError(
                f"cannot apply {step['target']} repair: stream changed after "
                "the repair transaction started"
            )
        # The fragment is truncated before its diagnostic is appended so a
        # crash between the two leaves a recoverable ``prefix`` state.  The
        # diagnostic line is the exact journaled line, so recovery can append
        # it idempotently without re-deriving it from discarded bytes.
        _truncate_file(target, step["prefix_bytes"])
        self._append_diagnostic_idempotent(step["diagnostic_line"])
        self._assert_repair_target(step)

    def _apply_repair_recovery(self, step: dict[str, Any]) -> None:
        target = self.path if step["target"] == "accepted" else self.quarantine_path
        if target is None:
            raise JsonlWriterError("repair target is not configured")
        current = _read_bytes(target)
        if _state_matches(current, step["before"]):
            _truncate_file(target, step["prefix_bytes"])
            current = _read_bytes(target)
        elif _state_matches(current, step["prefix"]):
            pass
        elif (
            len(current) >= step["prefix"]["bytes"]
            and _sha256(current[: step["prefix"]["bytes"]])
            == step["prefix"]["sha256"]
        ):
            # A later phase of this same transaction may already have
            # appended the accepted row or another paired diagnostic before
            # the process crashed.  Preserve that suffix and let the
            # idempotent append checks reconcile it.
            pass
        else:
            raise JsonlWriterError(
                f"cannot recover {step['target']} repair: unexpected stream bytes"
            )
        self._append_diagnostic_idempotent(step["diagnostic_line"])
        self._assert_repair_target(step)

    def _append_diagnostic_idempotent(self, line: str) -> None:
        target = self.quarantine_path or self.path
        current = _read_bytes(target)
        line_bytes = (line + "\n").encode("utf-8")
        if line_bytes in current.splitlines(keepends=True):
            return
        if current and not current.endswith(b"\n"):
            _truncate_file(target, current.rfind(b"\n") + 1)
        _append_lf_line(target, line, fsync_fn=_facade_fsync)

    def _append_accepted_idempotent(
        self,
        line: str,
        base: dict[str, Any],
    ) -> None:
        current = _read_bytes(self.path)
        line_bytes = (line + "\n").encode("utf-8")
        if _state_matches(current, base):
            _append_lf_line(self.path, line, fsync_fn=_facade_fsync)
            return
        if (
            len(current) == base["bytes"] + len(line_bytes)
            and current.endswith(line_bytes)
            and _sha256(current[: base["bytes"]]) == base["sha256"]
        ):
            return
        if len(current) > base["bytes"] and _sha256(current[: base["bytes"]]) == base["sha256"]:
            # A crash can leave only a prefix of the final line.  Remove that
            # uncommitted suffix and retry the durable append.
            _truncate_file(self.path, base["bytes"])
            _append_lf_line(self.path, line, fsync_fn=_facade_fsync)
            return
        raise JsonlWriterError(
            "cannot recover accepted append: stream prefix does not match journal"
        )

    def _assert_repair_target(self, step: dict[str, Any]) -> None:
        target = self.path if step["target"] == "accepted" else self.quarantine_path
        if target is None:
            raise JsonlWriterError("repair target is not configured")
        current = _read_bytes(target)
        if step["destination"] == step["target"]:
            line_bytes = (step["diagnostic_line"] + "\n").encode()
            expected_len = step["prefix"]["bytes"] + len(line_bytes)
            if (
                len(current) < expected_len
                or _sha256(current[: step["prefix"]["bytes"]])
                != step["prefix"]["sha256"]
                or current[
                    step["prefix"]["bytes"] : expected_len
                ]
                != line_bytes
            ):
                raise JsonlWriterError(
                    f"{step['target']} repair did not reach its journaled state"
                )
            return
        else:
            expected = step["prefix"]
        if not (
            len(current) >= expected["bytes"]
            and _sha256(current[: expected["bytes"]]) == expected["sha256"]
        ):
            raise JsonlWriterError(
                f"{step['target']} repair did not reach its journaled state"
            )

    def _recover_locked(
        self,
        *,
        include_committed_sequences: bool = False,
    ) -> JsonlRecoveryResult:
        repaired_journal = self._ensure_index_locked()
        operations = self._indexed_operations_locked()
        # Validate every pending target before repairing any stream or deleting
        # spools. A journal cannot supply paths: only the configured owner may
        # recover its accepted/quarantine transaction.
        for operation in operations.values():
            self._assert_transaction_owner(
                operation["start"], quarantine=True, recovering=True
            )
        self._cleanup_orphan_payloads()
        recovered = 0
        committed_sequences: list[int] = []
        if include_committed_sequences:
            connection = self._open_index_locked()
            try:
                committed_sequences.extend(
                    int(row[0])
                    for row in connection.execute(
                        "SELECT sequence FROM operations WHERE state = ?",
                        (_COMMITTED,),
                    ).fetchall()
                )
            finally:
                if connection is not self._index_connection:
                    connection.close()
        for operation_id, operation in sorted(
            operations.items(),
            key=lambda item: item[1]["start"]["sequence"],
        ):
            start = operation["start"]
            if operation["state"] == _ABORTED:
                if start.get("payload_file"):
                    _unlink_quietly(self.spool_directory / start["payload_file"])
                continue
            self._apply_transaction(start, initial=False)
            self._append_journal(
                {
                    "schema": JSONL_WRITER_SCHEMA,
                    "event": _COMMITTED,
                    "transaction_id": operation_id,
                    "sequence": start["sequence"],
                }
            )
            _unlink_quietly(
                self.spool_directory / start["payload_file"]
                if start.get("payload_file")
                else self.spool_directory / "missing"
            )
            recovered += 1
            committed_sequences.append(start["sequence"])
        return JsonlRecoveryResult(
            recovered_transactions=recovered,
            repaired_journal=repaired_journal,
            committed_sequences=tuple(sorted(committed_sequences)),
        )

    def _operation_record_locked(self, operation_id: str) -> dict[str, Any] | None:
        """Return one operation from the incremental index.

        ``_recover_locked`` has already synchronized the index while the
        stream locks are held, so this query does not reread the journal.
        """
        connection = self._open_index_locked()
        try:
            row = connection.execute(
                "SELECT state, sequence, start_json, start_offset, "
                "start_length, start_sha256, terminal_offset, "
                "terminal_length, terminal_sha256 FROM operations "
                "WHERE transaction_id = ?",
                (operation_id,),
            ).fetchone()
        finally:
            if connection is not self._index_connection:
                connection.close()
        if row is None:
            return None
        start = _jsonl.strict_json_loads_object(
            row[2], source="JSONL writer index"
        )
        self._verify_indexed_start_row(
            operation_id=operation_id,
            sequence=int(row[1]),
            start_json=row[2],
            start_offset=int(row[3]),
            start_length=int(row[4]),
            start_sha256=row[5],
        )
        if row[0] in {_COMMITTED, _ABORTED}:
            self._verify_indexed_terminal_row(
                operation_id=operation_id,
                state=row[0],
                sequence=int(row[1]),
                terminal_offset=row[6],
                terminal_length=row[7],
                terminal_sha256=row[8],
            )
        return {
            "state": row[0],
            "start": start,
        }

    def _next_sequence_locked(self) -> int:
        connection = self._open_index_locked()
        try:
            row = connection.execute(
                "SELECT COALESCE(MAX(sequence), 0) + 1 FROM operations"
            ).fetchone()
        finally:
            if connection is not self._index_connection:
                connection.close()
        return int(row[0])

    def _indexed_operations_locked(self) -> dict[str, dict[str, Any]]:
        connection = self._open_index_locked()
        try:
            rows = connection.execute(
                "SELECT transaction_id, state, sequence, start_json, "
                "start_offset, start_length, start_sha256 FROM operations "
                "WHERE state = ? ORDER BY sequence",
                (_STARTED,),
            ).fetchall()
        finally:
            if connection is not self._index_connection:
                connection.close()
        operations: dict[str, dict[str, Any]] = {}
        for row in rows:
            self._verify_indexed_start_row(
                operation_id=row[0],
                sequence=int(row[2]),
                start_json=row[3],
                start_offset=int(row[4]),
                start_length=int(row[5]),
                start_sha256=row[6],
            )
            operations[row[0]] = {
                "state": row[1],
                "start": _jsonl.strict_json_loads_object(
                    row[3], source="JSONL writer index"
                ),
            }
        return operations

    def _verify_indexed_start_row(
        self,
        *,
        operation_id: str,
        sequence: int,
        start_json: str,
        start_offset: int,
        start_length: int,
        start_sha256: str | None,
    ) -> None:
        """Verify one indexed start row without replaying the whole journal."""

        if start_offset < 0 or start_length <= 0:
            raise JsonlWriterError(
                f"indexed JSONL writer start row for {operation_id!r} has invalid bounds"
            )
        raw_line = _read_file_slice(
            self.transaction_path,
            start_offset,
            start_length,
        )
        if len(raw_line) != start_length or not raw_line.endswith(b"\n"):
            raise JsonlWriterError(
                f"indexed JSONL writer start row for {operation_id!r} is unavailable"
            )
        if start_sha256 is not None and _sha256(raw_line) != start_sha256:
            raise JsonlWriterError(
                f"indexed JSONL writer start row for {operation_id!r} does not match journal"
            )
        raw_record = raw_line[:-1]
        if raw_record.endswith(b"\r"):
            raw_record = raw_record[:-1]
        try:
            record = _jsonl.strict_json_loads_object(
                raw_record.decode("utf-8"),
                source=f"{self.transaction_path.name} indexed start row",
            )
        except (UnicodeDecodeError, _jsonl.StrictJsonlError) as exc:
            raise JsonlWriterError(
                f"indexed JSONL writer start row for {operation_id!r} is invalid"
            ) from exc
        _validate_journal_record(record)
        self._assert_transaction_owner(record)
        if (
            record["event"] != _STARTED
            or record["transaction_id"] != operation_id
            or record["sequence"] != sequence
            or _jsonl.strict_json_dumps(record) != start_json
        ):
            raise JsonlWriterError(
                f"indexed JSONL writer start row for {operation_id!r} does not match journal"
            )

    def _verify_indexed_terminal_row(
        self,
        *,
        operation_id: str,
        state: str,
        sequence: int,
        terminal_offset: int | None,
        terminal_length: int | None,
        terminal_sha256: str | None,
    ) -> None:
        """Verify the terminal row paired with one committed index operation."""

        if (
            terminal_offset is None
            or terminal_length is None
            or terminal_sha256 is None
            or terminal_offset < 0
            or terminal_length <= 0
        ):
            raise JsonlWriterError(
                f"indexed JSONL writer terminal row for {operation_id!r} is unavailable"
            )
        raw_line = _read_file_slice(
            self.transaction_path,
            int(terminal_offset),
            int(terminal_length),
        )
        if len(raw_line) != terminal_length or not raw_line.endswith(b"\n"):
            raise JsonlWriterError(
                f"indexed JSONL writer terminal row for {operation_id!r} is unavailable"
            )
        if _sha256(raw_line) != terminal_sha256:
            raise JsonlWriterError(
                f"indexed JSONL writer terminal row for {operation_id!r} does not match journal"
            )
        raw_record = raw_line[:-1]
        if raw_record.endswith(b"\r"):
            raw_record = raw_record[:-1]
        try:
            record = _jsonl.strict_json_loads_object(
                raw_record.decode("utf-8"),
                source=f"{self.transaction_path.name} indexed terminal row",
            )
        except (UnicodeDecodeError, _jsonl.StrictJsonlError) as exc:
            raise JsonlWriterError(
                f"indexed JSONL writer terminal row for {operation_id!r} is invalid"
            ) from exc
        _validate_journal_record(record)
        if (
            record["event"] != state
            or record["transaction_id"] != operation_id
            or record["sequence"] != sequence
        ):
            raise JsonlWriterError(
                f"indexed JSONL writer terminal row for {operation_id!r} does not match journal"
            )

    def _open_index_locked(self) -> sqlite3.Connection:
        """Open the durable sidecar index with full SQLite commit semantics."""
        if self._index_connection is not None:
            return self._index_connection
        _jsonl._ensure_parent_directory(self.index_path, "JSONL writer index")
        for attempt in range(2):
            if not self.index_path.exists():
                self._index_schema_ready = False
            connection = sqlite3.connect(self.index_path, timeout=60.0)
            try:
                connection.execute("PRAGMA busy_timeout = 60000")
                connection.execute("PRAGMA journal_mode = DELETE")
                # The append journal and accepted stream are individually fsynced
                # before this index is advanced. SQLite NORMAL keeps the index
                # crash-consistent while avoiding a second full device barrier for
                # every journal event; an uncommitted index tail is rebuilt from
                # the durable journal on the next opener.
                connection.execute("PRAGMA synchronous = NORMAL")
                if not self._index_schema_ready:
                    _ensure_index_schema(connection)
                    self._index_schema_ready = True
                connection.commit()
                return connection
            except sqlite3.DatabaseError:
                connection.close()
                self._index_schema_ready = False
                if attempt == 0:
                    _discard_index_files(self.index_path)
                    continue
                raise
            except BaseException:
                connection.close()
                raise
        raise JsonlWriterError("could not open JSONL writer index")

    def _ensure_index_locked(
        self,
        *,
        allow_expected_append: bool = False,
        expected_change_stamp: str | None = None,
    ) -> bool:
        """Sync only the journal tail into SQLite and return repair evidence.

        A missing or invalid index is rebuilt once from the journal. Ordinary
        appends read a bounded anchor plus bytes appended after the indexed
        offset. A filesystem change outside the writer's just-appended journal
        boundary triggers rare full verification before the index is trusted.
        """
        self._assert_journal_stream_owner()
        _jsonl._ensure_parent_directory(self.transaction_path, "JSONL writer journal")
        try:
            connection = self._open_index_locked()
            owns_connection = connection is not self._index_connection
            rebuilt = False
            prevalidated_payload: bytes | None = None
            try:
                meta = _index_meta(connection)
                journal_size = (
                    self.transaction_path.stat().st_size
                    if self.transaction_path.exists()
                    else 0
                )
                indexed_size = int(meta.get("journal_bytes", "0"))
                if meta and indexed_size > journal_size:
                    raise JsonlWriterError(
                        "JSONL writer journal is shorter than its indexed durable state"
                    )
                if meta and indexed_size == journal_size and not _journal_anchor_matches(
                    self.transaction_path, meta
                ):
                    raise JsonlWriterError(
                        "JSONL writer journal bytes do not match indexed durable state"
                    )
                if (
                    meta
                    and indexed_size < journal_size
                    and not _journal_prefix_anchor_matches(
                        self.transaction_path, indexed_size, meta
                    )
                ):
                    raise JsonlWriterError(
                        "JSONL writer journal prefix does not match indexed durable state"
                    )
                index_mismatch = (
                    not meta
                    or not _index_consistent(connection, meta)
                )
                unexpected_change = (
                    not index_mismatch
                    and meta
                    and (
                        (
                            expected_change_stamp is not None
                            and not _journal_change_stamp_matches(
                                self.transaction_path,
                                expected_change_stamp,
                            )
                        )
                        or (
                            expected_change_stamp is None
                            and not allow_expected_append
                            and not _journal_change_matches(
                                self.transaction_path,
                                meta,
                            )
                        )
                    )
                )
                if unexpected_change:
                    # A cooperative writer knows when it just appended the
                    # journal tail. Any other filesystem change is ambiguous:
                    # validate the complete journal against the indexed rows
                    # before allowing recovery or a new append to proceed.
                    prevalidated_payload = self._validate_unexpected_journal_change(
                        connection,
                        meta,
                        indexed_size,
                    )
                    connection.execute("DELETE FROM operations")
                    connection.execute("DELETE FROM journal_meta")
                    rebuilt = True
                    indexed_size = 0
                    meta = {}
                if index_mismatch:
                    connection.execute("DELETE FROM operations")
                    connection.execute("DELETE FROM journal_meta")
                    if owns_connection:
                        connection.commit()
                    rebuilt = True
                    indexed_size = 0
                    meta = {}

                tail = _read_file_range(self.transaction_path, indexed_size)
                if tail and not tail.endswith(b"\n"):
                    self._assert_pending_owner_before_journal_repair(
                        _read_bytes(self.transaction_path)
                    )
                    last_newline = tail.rfind(b"\n")
                    keep = indexed_size + (last_newline + 1 if last_newline >= 0 else 0)
                    _truncate_file(self.transaction_path, keep)
                    tail = tail[: last_newline + 1] if last_newline >= 0 else b""
                    journal_size = keep
                    rebuilt = True

                if rebuilt and indexed_size == 0:
                    # A rebuild parses the entire durable journal, including
                    # all rows predating the index.
                    payload = (
                        prevalidated_payload
                        if prevalidated_payload is not None
                        else _read_bytes(self.transaction_path)
                    )
                    self._index_journal_bytes(connection, payload, 0)
                elif tail:
                    self._index_journal_bytes(connection, tail, indexed_size)

                if rebuilt:
                    connection.execute("DELETE FROM index_tombstones")
                journal_size = (
                    self.transaction_path.stat().st_size
                    if self.transaction_path.exists()
                    else 0
                )
                _set_index_meta(connection, self.transaction_path, journal_size)
                if owns_connection:
                    connection.commit()
            finally:
                if owns_connection:
                    connection.close()
            if journal_size != indexed_size or rebuilt:
                _fsync_directory(self.index_path.parent)
            return rebuilt
        except sqlite3.DatabaseError as exc:
            # The journal is authoritative.  A corrupt sidecar can be safely
            # discarded and reconstructed under the already-held stream lock.
            if self._index_connection is not None:
                self._index_connection.close()
                self._index_connection = None
            self._index_schema_ready = False
            _discard_index_files(self.index_path)
            connection = self._open_index_locked()
            try:
                payload = _read_bytes(self.transaction_path)
                self._index_journal_bytes(connection, payload, 0)
                _set_index_meta(connection, self.transaction_path, len(payload))
                connection.commit()
            finally:
                connection.close()
            _fsync_directory(self.index_path.parent)
            return True

    def _validate_unexpected_journal_change(
        self,
        connection: sqlite3.Connection,
        meta: dict[str, str],
        indexed_size: int,
    ) -> bytes:
        """Validate a changed journal against the durable indexed prefix.

        This path is intentionally O(N) and only runs after the journal's
        persisted filesystem change stamp differs from the last writer-owned
        state. The normal append path remains bounded by the indexed tail.
        """

        payload = _read_bytes(self.transaction_path)
        if payload and not payload.endswith(b"\n"):
            self._assert_pending_owner_before_journal_repair(payload)
            last_newline = payload.rfind(b"\n")
            keep = last_newline + 1 if last_newline >= 0 else 0
            _truncate_file(self.transaction_path, keep)
            payload = payload[:keep]

        candidate = sqlite3.connect(":memory:")
        try:
            candidate.execute("PRAGMA synchronous = OFF")
            _ensure_index_schema(candidate)
            self._index_journal_bytes(candidate, payload, 0)
            self._assert_existing_index_matches_candidate(
                connection,
                candidate,
                indexed_size,
            )
        finally:
            candidate.close()
        return payload

    def _assert_existing_index_matches_candidate(
        self,
        connection: sqlite3.Connection,
        candidate: sqlite3.Connection,
        indexed_size: int,
    ) -> None:
        columns = (
            "transaction_id, sequence, state, start_json, start_offset, "
            "start_length, start_sha256, terminal_offset, terminal_length, "
            "terminal_sha256"
        )
        current_rows = connection.execute(
            f"SELECT {columns} FROM operations ORDER BY sequence"
        ).fetchall()
        candidate_rows = {
            row[0]: row
            for row in candidate.execute(
                f"SELECT {columns} FROM operations ORDER BY sequence"
            ).fetchall()
        }
        for current in current_rows:
            transaction_id = current[0]
            candidate_row = candidate_rows.get(transaction_id)
            if candidate_row is None:
                raise JsonlWriterError(
                    "JSONL writer journal changed an indexed transaction row"
                )
            if tuple(candidate_row[1:7]) != tuple(current[1:7]):
                raise JsonlWriterError(
                    f"JSONL writer journal changed indexed start row for {transaction_id!r}"
                )
            current_state = current[2]
            candidate_state = candidate_row[2]
            if current_state in {_COMMITTED, _ABORTED}:
                if tuple(candidate_row[2:]) != tuple(current[2:]):
                    raise JsonlWriterError(
                        f"JSONL writer journal changed indexed terminal row for {transaction_id!r}"
                    )
            elif candidate_state != _STARTED:
                terminal_offset = candidate_row[7]
                if (
                    terminal_offset is None
                    or int(terminal_offset) < indexed_size
                ):
                    raise JsonlWriterError(
                        f"JSONL writer journal inserted a terminal row before its indexed tail "
                        f"for {transaction_id!r}"
                    )

    def _index_journal_bytes(
        self,
        connection: sqlite3.Connection,
        payload: bytes,
        offset: int,
    ) -> None:
        for line_number, raw_line in enumerate(payload.splitlines(keepends=True), start=1):
            if not raw_line.endswith(b"\n"):
                raise JsonlWriterError("invalid JSONL writer journal trailing record")
            raw_record = raw_line[:-1]
            if raw_record.endswith(b"\r"):
                raw_record = raw_record[:-1]
            if not raw_record:
                offset += len(raw_line)
                continue
            try:
                record = _jsonl.strict_json_loads_object(
                    raw_record.decode("utf-8"),
                    source=f"{self.transaction_path.name} at line {line_number}",
                )
            except (UnicodeDecodeError, _jsonl.StrictJsonlError) as exc:
                raise JsonlWriterError(
                    f"invalid JSONL writer journal at line {line_number}"
                ) from exc
            _validate_journal_record(record)
            event = record["event"]
            transaction_id = record["transaction_id"]
            if event == _STARTED:
                self._assert_transaction_owner(record)
                payload_json = _jsonl.strict_json_dumps(record)
                try:
                    connection.execute(
                        "INSERT INTO operations "
                        "(transaction_id, sequence, state, start_json, "
                        "start_offset, start_length, start_sha256, payload_file, "
                        "terminal_offset, terminal_length, terminal_sha256) "
                        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, NULL, NULL, NULL)",
                        (
                            transaction_id,
                            record["sequence"],
                            _STARTED,
                            payload_json,
                            offset,
                            len(raw_line),
                            _sha256(raw_line),
                            record.get("payload_file"),
                        ),
                    )
                except sqlite3.IntegrityError as exc:
                    raise JsonlWriterError(
                        f"duplicate JSONL writer transaction start {transaction_id!r}"
                    ) from exc
            else:
                row = connection.execute(
                    "SELECT sequence, state FROM operations "
                    "WHERE transaction_id = ?",
                    (transaction_id,),
                ).fetchone()
                if row is None:
                    raise JsonlWriterError(
                        f"JSONL writer journal event has no start record for {transaction_id!r}"
                    )
                if int(row[0]) != record["sequence"]:
                    raise JsonlWriterError(
                        f"transaction {transaction_id!r} terminal sequence does not match start"
                    )
                if row[1] != _STARTED:
                    raise JsonlWriterError(
                        f"transaction {transaction_id!r} has multiple terminal events"
                    )
                connection.execute(
                    "UPDATE operations SET state = ?, terminal_offset = ?, "
                    "terminal_length = ?, terminal_sha256 = ? "
                    "WHERE transaction_id = ?",
                    (
                        event,
                        offset,
                        len(raw_line),
                        _sha256(raw_line),
                        transaction_id,
                    ),
                )
            offset += len(raw_line)

    def _cleanup_orphan_payloads(self) -> None:
        """Retain payloads only for transactions still awaiting recovery."""

        if not self.spool_directory.exists():
            return
        try:
            candidates = tuple(self.spool_directory.iterdir())
        except OSError as exc:
            raise JsonlWriterError(
                f"could not inspect JSONL writer payload spool {self.spool_directory.name!r}"
            ) from exc
        for candidate in candidates:
            if not candidate.is_file():
                continue
            if candidate.name.endswith(".payload"):
                connection = self._open_index_locked()
                try:
                    row = connection.execute(
                        "SELECT 1 FROM operations "
                        "WHERE payload_file = ? AND state = ? LIMIT 1",
                        (candidate.name, _STARTED),
                    ).fetchone()
                finally:
                    if connection is not self._index_connection:
                        connection.close()
                if row is None:
                    _unlink_quietly(candidate)
            elif candidate.name.endswith(".payload.tmp"):
                _unlink_quietly(candidate)

    def _assert_transaction_owner(
        self, start: dict[str, Any], *, quarantine: bool = False, recovering: bool = False
    ) -> None:
        if start.get("stream_path_sha256") != _path_sha256(self.path):
            raise JsonlWriterError("JSONL writer journal stream owner mismatch")
        if quarantine:
            # A pending append with no quarantine work is independent of the
            # configured diagnostic destination. This permits explicit repair
            # to choose its default sibling after recovering an ordinary append.
            if (
                recovering
                and start.get("quarantine_path_sha256") is None
                and self.quarantine_path == _default_quarantine_path(self.path)
                and not start.get("quarantine_lines")
                and not any(
                    step.get("target") == "quarantine"
                    or step.get("destination") == "quarantine"
                    for step in start.get("repair_steps", [])
                )
            ):
                return
            expected = (
                _path_sha256(self.quarantine_path)
                if self.quarantine_path is not None
                else None
            )
            if start.get("quarantine_path_sha256") != expected:
                raise JsonlWriterError("JSONL writer journal quarantine owner mismatch")

    def _assert_replay_owner_before_torn_journal_repair(self, operation_id: str) -> None:
        """Reject a wrong-target retry before recovery can discard a WAL tail.

        Healthy appends inspect one byte, not the full historical journal.
        A torn journal already requires a complete-prefix validation on repair.
        """
        try:
            with self.transaction_path.open("rb") as handle:
                handle.seek(0, 2)
                if handle.tell() == 0:
                    return
                handle.seek(-1, 2)
                if handle.read(1) == b"\n":
                    return
                handle.seek(0)
                payload = handle.read()
        except FileNotFoundError:
            return
        self._assert_pending_owner_before_journal_repair(
            payload, replay_operation_id=operation_id
        )

    def _assert_pending_owner_before_journal_repair(
        self, payload: bytes, *, replay_operation_id: str | None = None
    ) -> None:
        """Validate pending/retried targets before discarding incomplete WAL."""
        records = []
        complete = payload[: payload.rfind(b"\n") + 1]
        for raw in complete.splitlines():
            if not raw.strip():
                continue
            try:
                record = _jsonl.strict_json_loads_object(raw.decode("utf-8"))
            except (UnicodeDecodeError, _jsonl.StrictJsonlError) as exc:
                raise JsonlWriterError("invalid JSONL writer journal") from exc
            _validate_journal_record(record)
            if record["event"] == _STARTED:
                self._assert_transaction_owner(record)
            records.append(record)
        for operation_id, operation in _operation_records(records).items():
            if operation_id == replay_operation_id:
                self._assert_transaction_owner(operation["start"], quarantine=True)
            if operation["state"] == "pending":
                self._assert_transaction_owner(
                    operation["start"], quarantine=True, recovering=True
                )

    def _assert_journal_stream_owner(self) -> None:
        """Check the durable owner before index synchronization can repair WAL.

        Reading only the first nonempty row keeps ordinary appends independent
        of journal length. Rebuild/tail ingestion validates every start row,
        and indexed replay validates the referenced start against the journal.
        """
        try:
            handle = self.transaction_path.open("rb")
        except FileNotFoundError:
            return
        with handle:
            for raw in handle:
                if not raw.strip():
                    continue
                if not raw.endswith(b"\n"):
                    # A first interrupted write has no durable owner yet.
                    return
                try:
                    record = _jsonl.strict_json_loads_object(raw.decode("utf-8"))
                except (UnicodeDecodeError, _jsonl.StrictJsonlError) as exc:
                    raise JsonlWriterError("invalid JSONL writer journal owner") from exc
                _validate_journal_record(record)
                if record["event"] != _STARTED:
                    raise JsonlWriterError("JSONL writer journal has no initial owner")
                self._assert_transaction_owner(record)
                return

    def _read_journal_locked(self) -> tuple[list[dict[str, Any]], bool]:
        if not self.transaction_path.exists():
            return [], False
        payload = self.transaction_path.read_bytes()
        repaired = False
        if payload and not payload.endswith(b"\n"):
            raise JsonlWriterError("unterminated JSONL writer journal record")
        records: list[dict[str, Any]] = []
        for line_number, raw_line in enumerate(payload.splitlines(), start=1):
            if not raw_line:
                continue
            try:
                record = _jsonl.strict_json_loads_object(
                    raw_line.decode("utf-8"),
                    source=f"{self.transaction_path.name} at line {line_number}",
                )
            except (UnicodeDecodeError, _jsonl.StrictJsonlError) as exc:
                raise JsonlWriterError(
                    f"invalid JSONL writer journal at line {line_number}"
                ) from exc
            _validate_journal_record(record)
            if record["event"] == _STARTED:
                self._assert_transaction_owner(record)
            records.append(record)
        # Explicit journal inspection must enforce the same transaction
        # cardinality rules as incremental index synchronization.
        _operation_records(records)
        return records, repaired

    def _append_journal(self, record: dict[str, Any]) -> None:
        line = _jsonl.strict_json_text_for_path(record, self.transaction_path)
        _jsonl._ensure_parent_directory(self.transaction_path, "JSONL writer journal")
        _append_lf_line(self.transaction_path, line, fsync_fn=_DURABLE_FSYNC)
        _fsync_directory(self.transaction_path.parent)
        # Advance the sidecar only after the journal line itself is durable.
        # If this process dies before the update, the next opener consumes the
        # journal tail from the previous indexed offset.
        self._ensure_index_locked(
            allow_expected_append=True,
            expected_change_stamp=_journal_change_stamp(self.transaction_path),
        )

    def _write_payload_spool(self, operation_id: str, payload: bytes) -> Path:
        _jsonl._ensure_parent_directory(
            self.spool_directory / "directory_marker",
            "JSONL writer payload spool",
        )
        filename = _spool_filename(operation_id)
        path = self.spool_directory / filename
        temporary = self.spool_directory / f".{filename}.tmp"
        with temporary.open("wb") as handle:
            handle.write(payload)
            handle.flush()
            _DURABLE_FSYNC(handle.fileno())
        os.replace(temporary, path)
        _fsync_directory(self.spool_directory)
        return path

    def _is_committed(self, operation_id: str) -> bool:
        return (self._operation_record_locked(operation_id) or {}).get("state") == _COMMITTED

    def _lock_paths(self) -> tuple[Path | None, ...]:
        # The transaction stream is caller-configurable. Include it in the
        # same stable lock set so custom journals cannot race each other or
        # their SQLite sidecar during recovery.
        return (
            self.path,
            self.quarantine_path,
            self.transaction_path if self._custom_transaction_path else None,
        )


def _open_lf_text(path: Path, mode: str, *, encoding: str) -> Any:
    """Open a text stream that writes exactly one LF byte per ``\\n``.

    Journal offsets, spool hashes and idempotent-append checks are computed
    over ``line + "\\n"`` encoded as UTF-8.  Without ``newline=""`` Python's
    text layer would translate ``\\n`` to CRLF on Windows and every recorded
    byte length and digest would disagree with the file.
    """

    return open(path, mode, encoding=encoding, newline="")


def _facade_fsync(fd: int) -> None:
    # Resolved per call so a patched ``libreevolve.core.jsonl.os.fsync``
    # still faults accepted-stream appends exactly as the plain helpers do.
    _jsonl.os.fsync(fd)


def _append_lf_line(
    path: Path,
    line: str,
    *,
    fsync_fn: Any,
) -> None:
    _storage.append_serialized_jsonl_line(
        path,
        line,
        open_fn=_open_lf_text,
        fsync_fn=fsync_fn,
    )


def iter_jsonl_writer_records(path: Path) -> Iterable[dict[str, Any]]:
    """Yield validated journal records for a stream without mutating it."""

    writer = JsonlWriter(path)
    yield from writer.journal_records()


def _rejected_record_diagnostic(
    record: Any,
    exc: Exception,
    retention_mode: str,
) -> dict[str, Any]:
    """Build the redacted rejected-record quarantine diagnostic.

    The field layout matches :func:`libreevolve.core.jsonl.append_quarantine_record`
    so :func:`libreevolve.core.jsonl.iter_quarantine_records` validates it; the
    writer appends it transactionally so a retried operation stays idempotent.
    """

    snapshot = _jsonl._safe_record_repr(record, mode=retention_mode)
    diagnostic: dict[str, Any] = {
        "error": exc.__class__.__name__,
        "message": _jsonl._json_error_message(record, exc),
        "record_type": type(record).__name__,
        "record_repr_retention": snapshot["retention"],
    }
    if snapshot["text"] is not None:
        diagnostic["record_repr"] = snapshot["text"]
        diagnostic["record_repr_truncated"] = snapshot["truncated"]
    if snapshot["error"] is not None:
        diagnostic["record_repr_error"] = snapshot["error"]
    return diagnostic


def _validate_complete_rows_before_repair(path: Path | None) -> None:
    """Never discard a tail to conceal malformed newline-terminated evidence."""
    if path is None or not path.exists():
        return
    with path.open("rb") as handle:
        for line_number, raw in enumerate(handle, start=1):
            if not raw.endswith(b"\n"):
                return
            if not raw.strip():
                continue
            try:
                record = _jsonl.strict_json_loads_object(
                    raw.decode("utf-8"), source=f"{path.name} at line {line_number}"
                )
                _jsonl.strict_json_dumps(record)
            except (UnicodeDecodeError, ValueError, TypeError) as exc:
                raise JsonlWriterError(
                    f"cannot repair invalid complete JSONL row in {path.name} "
                    f"at line {line_number}"
                ) from exc


def _repair_step(
    target: Path,
    target_role: str,
    destination: Path,
    destination_role: str,
    retention_mode: str,
    operation_id: str,
) -> dict[str, Any]:
    before_bytes = _read_bytes(target)
    keep_bytes = before_bytes.rfind(b"\n") + 1
    fragment = before_bytes[keep_bytes:]
    diagnostic = _jsonl._partial_jsonl_diagnostic(
        target,
        fragment,
        keep_bytes,
        retention_mode=retention_mode,
    )
    diagnostic["transaction_id"] = operation_id
    diagnostic_line = _jsonl.strict_json_dumps(diagnostic)
    prefix = before_bytes[:keep_bytes]
    return {
        "target": target_role,
        "destination": destination_role,
        "target_path_sha256": _path_sha256(target),
        "destination_path_sha256": _path_sha256(destination),
        "before": _state(before_bytes),
        "prefix": _state(prefix),
        "prefix_bytes": keep_bytes,
        "after": _state(
            prefix
            + (
                (diagnostic_line + "\n").encode()
                if destination_role == target_role
                else b""
            )
        ),
        "fragment_bytes": len(fragment),
        "fragment_sha256": _sha256(fragment),
        "diagnostic_line": diagnostic_line,
    }


def _predicted_accepted_base(
    before: dict[str, Any],
    steps: list[dict[str, Any]],
    accepted_path: Path,
) -> dict[str, Any]:
    state = dict(before)
    for step in steps:
        if step["target"] != "accepted":
            continue
        if step["destination"] == "accepted":
            state = step["after"]
        else:
            state = step["prefix"]
    return state


def _state(data: bytes) -> dict[str, Any]:
    return {"bytes": len(data), "sha256": _sha256(data)}


def _file_state(path: Path | None) -> dict[str, Any] | None:
    if path is None:
        return None
    return _state(_read_bytes(path))


def _read_bytes(path: Path | None) -> bytes:
    if path is None or not path.exists():
        return b""
    try:
        return path.read_bytes()
    except OSError as exc:
        raise JsonlWriterError(f"could not read JSONL stream {path.name!r}") from exc


def _truncate_file(path: Path, length: int) -> None:
    _jsonl._ensure_parent_directory(path, "strict JSONL file")
    with path.open("r+b" if path.exists() else "w+b") as handle:
        handle.truncate(length)
        handle.flush()
        _DURABLE_FSYNC(handle.fileno())


def _state_matches(data: bytes, expected: dict[str, Any]) -> bool:
    return len(data) == expected["bytes"] and _sha256(data) == expected["sha256"]


def _is_torn(path: Path) -> bool:
    payload = _read_bytes(path)
    return bool(payload) and not payload.endswith(b"\n")


def _fsync_directory(path: Path) -> None:
    try:
        fd = _DURABLE_OPEN(path, os.O_RDONLY)
    except OSError:
        return
    try:
        try:
            _DURABLE_FSYNC(fd)
        except OSError:
            return
    finally:
        _DURABLE_CLOSE(fd)


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _path_sha256(path: Path | None) -> str | None:
    if path is None:
        return None
    return _sha256(str(path.resolve(strict=False)).encode("utf-8"))


def _same_path(left: Path, right: Path) -> bool:
    return os.path.normcase(str(left.resolve(strict=False))) == os.path.normcase(
        str(right.resolve(strict=False))
    )


def _default_quarantine_path(path: Path) -> Path:
    """Return a distinct conventional quarantine sibling for one stream."""

    name = path.name
    if name.endswith(".jsonl"):
        return path.with_name(f"{name[:-len('.jsonl')]}_invalid.jsonl")
    return path.with_name(f"{name}.invalid.jsonl")


def _normalise_operation_id(value: str | None) -> str:
    result = uuid.uuid4().hex if value is None else value
    if not isinstance(result, str) or not _OPERATION_ID.fullmatch(result):
        raise ValueError(
            "operation_id must be 1-128 characters using letters, numbers, "
            "period, underscore, colon, or hyphen"
        )
    return result


def _spool_filename(operation_id: str) -> str:
    """Return a portable payload name while retaining the original op id."""
    return f"{_sha256(operation_id.encode('utf-8'))}.payload"


def _diagnostic_identity(diagnostic: dict[str, Any]) -> str:
    """Hash stable quarantine meaning while ignoring process-local repr noise."""
    stable: dict[str, Any] = {}
    for key, value in diagnostic.items():
        if key == "transaction_id":
            continue
        if key == "record_repr_retention" and isinstance(value, dict):
            # The raw repr hash/length can change for otherwise identical
            # objects whose repr contains a process address. Retention policy
            # and truncation semantics remain useful identity inputs.
            stable[key] = {
                item_key: item_value
                for item_key, item_value in value.items()
                if item_key
                in {"retention_mode", "retention_policy", "max_chars", "truncated"}
            }
            continue
        stable[key] = _normalise_identity_value(value)
    text = _jsonl.strict_json_dumps(
        stable,
        sort_keys=True,
        separators=(",", ":"),
    )
    return _sha256(text.encode("utf-8"))


def _normalise_identity_value(value: Any) -> Any:
    if isinstance(value, str):
        return _MEMORY_ADDRESS.sub("<memory-address>", value)
    if isinstance(value, list):
        return [_normalise_identity_value(item) for item in value]
    if isinstance(value, dict):
        return {
            str(key): _normalise_identity_value(item)
            for key, item in value.items()
            if key != "transaction_id"
        }
    return value


def _read_file_range(path: Path, offset: int) -> bytes:
    if not path.exists():
        return b""
    try:
        with path.open("rb") as handle:
            handle.seek(offset)
            return handle.read()
    except OSError as exc:
        raise JsonlWriterError(
            f"could not read JSONL writer journal {path.name!r}"
        ) from exc


def _read_file_slice(path: Path, offset: int, length: int) -> bytes:
    """Read one bounded journal row for indexed integrity verification."""

    if not path.exists():
        return b""
    try:
        with path.open("rb") as handle:
            handle.seek(offset)
            return handle.read(length)
    except OSError as exc:
        raise JsonlWriterError(
            f"could not read JSONL writer journal {path.name!r}"
        ) from exc


def _index_meta(connection: sqlite3.Connection) -> dict[str, str]:
    return {
        str(key): str(value)
        for key, value in connection.execute(
            "SELECT key, value FROM journal_meta"
        ).fetchall()
    }


def _ensure_index_schema(connection: sqlite3.Connection) -> None:
    """Create/migrate sidecar tables only when the schema is actually absent."""
    operations_exists = connection.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'operations'"
    ).fetchone()
    if operations_exists is not None:
        columns = {
            row[1] for row in connection.execute("PRAGMA table_info(operations)")
        }
        trigger_names = {
            row[0]
            for row in connection.execute(
                "SELECT name FROM sqlite_master WHERE type = 'trigger' "
                "AND name IN ('operations_inserted', 'operations_deleted', "
                "'operations_updated', 'operations_start_updated')"
            )
        }
        audit_exists = connection.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' "
            "AND name = 'index_audit'"
        ).fetchone()
        index_names = {
            row[1]
            for row in connection.execute("PRAGMA index_list(operations)")
        }
        if (
            "payload_file" in columns
            and "start_sha256" in columns
            and {
                "terminal_offset",
                "terminal_length",
                "terminal_sha256",
            }.issubset(columns)
            and audit_exists is not None
            and "operations_state_sequence_idx" in index_names
            and trigger_names == {
                "operations_inserted",
                "operations_deleted",
                "operations_updated",
            }
        ):
            return

    connection.execute(
        "CREATE TABLE IF NOT EXISTS journal_meta ("
        "key TEXT PRIMARY KEY, value TEXT NOT NULL"
        ")"
    )
    connection.execute(
        "CREATE TABLE IF NOT EXISTS operations ("
        "transaction_id TEXT PRIMARY KEY, sequence INTEGER NOT NULL UNIQUE, "
        "state TEXT NOT NULL, start_json TEXT NOT NULL, "
        "start_offset INTEGER NOT NULL, start_length INTEGER NOT NULL, "
        "start_sha256 TEXT, "
        "terminal_offset INTEGER, terminal_length INTEGER, "
        "terminal_sha256 TEXT, "
        "payload_file TEXT"
        ")"
    )
    if "start_sha256" not in {
        row[1] for row in connection.execute("PRAGMA table_info(operations)")
    }:
        connection.execute("ALTER TABLE operations ADD COLUMN start_sha256 TEXT")
    if "payload_file" not in {
        row[1] for row in connection.execute("PRAGMA table_info(operations)")
    }:
        connection.execute("ALTER TABLE operations ADD COLUMN payload_file TEXT")
    columns = {
        row[1] for row in connection.execute("PRAGMA table_info(operations)")
    }
    if "terminal_offset" not in columns:
        connection.execute("ALTER TABLE operations ADD COLUMN terminal_offset INTEGER")
    if "terminal_length" not in columns:
        connection.execute("ALTER TABLE operations ADD COLUMN terminal_length INTEGER")
    if "terminal_sha256" not in columns:
        connection.execute("ALTER TABLE operations ADD COLUMN terminal_sha256 TEXT")
    connection.execute(
        "CREATE INDEX IF NOT EXISTS operations_payload_file_idx "
        "ON operations(payload_file)"
    )
    connection.execute(
        "CREATE INDEX IF NOT EXISTS operations_state_sequence_idx "
        "ON operations(state, sequence)"
    )
    connection.execute(
        "CREATE TABLE IF NOT EXISTS index_tombstones ("
        "id INTEGER PRIMARY KEY AUTOINCREMENT, reason TEXT NOT NULL"
        ")"
    )
    connection.execute(
        "CREATE TABLE IF NOT EXISTS index_audit ("
        "id INTEGER PRIMARY KEY CHECK (id = 1), mutation_count INTEGER NOT NULL"
        ")"
    )
    connection.execute(
        "INSERT OR IGNORE INTO index_audit(id, mutation_count) VALUES (1, 0)"
    )
    connection.executescript(
        "DROP TRIGGER IF EXISTS operations_inserted; "
        "DROP TRIGGER IF EXISTS operations_updated; "
        "DROP TRIGGER IF EXISTS operations_start_updated; "
        "DROP TRIGGER IF EXISTS operations_deleted; "
        "CREATE TRIGGER operations_inserted AFTER INSERT ON operations BEGIN "
        "UPDATE index_audit SET mutation_count = mutation_count + 1 WHERE id = 1; END; "
        "CREATE TRIGGER operations_updated AFTER UPDATE ON operations BEGIN "
        "UPDATE index_audit SET mutation_count = mutation_count + 1 WHERE id = 1; END; "
        "CREATE TRIGGER IF NOT EXISTS operations_deleted "
        "AFTER DELETE ON operations BEGIN "
        "UPDATE index_audit SET mutation_count = mutation_count + 1 WHERE id = 1; END;"
    )


def _index_consistent(
    connection: sqlite3.Connection,
    meta: dict[str, str],
) -> bool:
    """Check O(1) mutation and sequence invariants before trusting the index."""
    required = {
        "max_sequence",
        "index_mutation_count",
        "journal_change_stamp",
        "journal_integrity_version",
    }
    if not required.issubset(meta):
        return False
    try:
        current_mutation_count = connection.execute(
            "SELECT mutation_count FROM index_audit WHERE id = 1"
        ).fetchone()
        if current_mutation_count is None:
            return False
        max_sequence = connection.execute(
            "SELECT COALESCE(MAX(sequence), 0) FROM operations"
        ).fetchone()[0]
        return (
            int(meta["max_sequence"]) == int(max_sequence)
            and int(meta["index_mutation_count"])
            == int(current_mutation_count[0])
        )
    except (TypeError, ValueError, sqlite3.DatabaseError):
        return False


def _set_index_meta(
    connection: sqlite3.Connection,
    journal_path: Path,
    journal_size: int,
) -> None:
    head, tail = _read_file_anchors(journal_path, journal_size)
    max_sequence = connection.execute(
        "SELECT COALESCE(MAX(sequence), 0) FROM operations"
    ).fetchone()[0]
    mutation_count = connection.execute(
        "SELECT mutation_count FROM index_audit WHERE id = 1"
    ).fetchone()[0]
    values = {
        "journal_bytes": str(journal_size),
        "journal_head_sha256": _sha256(head),
        "journal_tail_sha256": _sha256(tail),
        "journal_path_sha256": _path_sha256(journal_path) or "",
        "journal_change_stamp": _journal_change_stamp(journal_path),
        "journal_integrity_version": "2",
        "max_sequence": str(max_sequence),
        "index_mutation_count": str(mutation_count),
    }
    connection.executemany(
        "INSERT INTO journal_meta(key, value) VALUES (?, ?) "
        "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
        values.items(),
    )


def _journal_stat(path: Path) -> os.stat_result | None:
    """Return the journal's stat result, or ``None`` when it does not exist."""

    try:
        return path.stat()
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise JsonlWriterError(
            f"could not inspect JSONL writer journal {path.name!r}"
        ) from exc


def _journal_stat_identity(stat_result: os.stat_result) -> str:
    return ":".join(
        str(value)
        for value in (
            getattr(stat_result, "st_dev", 0),
            getattr(stat_result, "st_ino", 0),
            getattr(stat_result, "st_size", 0),
            getattr(stat_result, "st_mtime_ns", 0),
            getattr(stat_result, "st_ctime_ns", 0),
        )
    )


def _journal_stamp_is_racy(stat_result: os.stat_result) -> bool:
    """Return whether later same-tick writes could reuse this metadata.

    Like Git's racy-index rule, metadata is trusted only once the file's last
    change is older than any filesystem timestamp tick. A file timestamp ahead
    of the local clock (for example on a skewed network share) is also racy.
    """

    newest_change_ns = max(
        int(getattr(stat_result, "st_mtime_ns", 0)),
        int(getattr(stat_result, "st_ctime_ns", 0)),
    )
    return time.time_ns() - newest_change_ns < _RACY_STAMP_WINDOW_NS


def _journal_content_digest(path: Path, size: int) -> str:
    """Digest the journal bytes that a racy change stamp vouches for.

    Reads at most ``_RACY_DIGEST_MAX_BYTES`` bytes in fixed chunks: the whole
    journal when it fits, else the leading and trailing halves of that budget. The size is part of the digest so truncation is never hidden.
    """

    digest = hashlib.sha256(f"{size}:".encode("ascii"))
    if size <= _RACY_DIGEST_MAX_BYTES:
        regions = ((0, size),)
    else:
        half = _RACY_DIGEST_MAX_BYTES // 2
        regions = ((0, half), (size - half, half))
    try:
        with path.open("rb") as handle:
            for start, length in regions:
                handle.seek(start)
                remaining = length
                while remaining > 0:
                    chunk = handle.read(min(_RACY_DIGEST_CHUNK_BYTES, remaining))
                    if not chunk:
                        break
                    digest.update(chunk)
                    remaining -= len(chunk)
                # A short read means the file shrank mid-digest; recording the
                # shortfall keeps the digest distinct from the full-size bytes.
                digest.update(f"|{start}:{length - remaining}".encode("ascii"))
    except FileNotFoundError:
        return "missing"
    except OSError as exc:
        raise JsonlWriterError(
            f"could not inspect JSONL writer journal {path.name!r}"
        ) from exc
    return digest.hexdigest()


def _journal_change_stamp(path: Path) -> str:
    """Return a local filesystem change identity for the journal file.

    The stamp detects ordinary external replacement or mutation so the writer
    can switch to rare full verification. It is cooperative evidence, not a
    defense against a privileged actor that can restore file metadata.

    Stat metadata alone misses a same-size rewrite inside one filesystem
    timestamp tick, so a stamp captured while the journal's metadata is still
    racy also records a bounded content digest (see
    ``_journal_change_stamp_matches``). Settled stamps stay O(1).
    """

    stat_result = _journal_stat(path)
    if stat_result is None:
        return "missing"
    identity = _journal_stat_identity(stat_result)
    if not _journal_stamp_is_racy(stat_result):
        return identity
    content = _journal_content_digest(path, int(stat_result.st_size))
    return f"{identity}:{_STAMP_DIGEST_PREFIX}{content}"


def _journal_change_stamp_matches(path: Path, expected: str | None) -> bool:
    """Return whether the journal still matches a stamp captured earlier.

    Metadata must match first. When the expected stamp was racy, the journal's
    content digest must match too, whatever the current clock says: equal
    timestamps from a racy capture prove nothing about the bytes.
    """

    if expected is None:
        return False
    stat_result = _journal_stat(path)
    if stat_result is None:
        return expected == "missing"
    identity = _journal_stat_identity(stat_result)
    expected_identity, separator, expected_digest = expected.partition(
        f":{_STAMP_DIGEST_PREFIX}"
    )
    if expected_identity != identity:
        return False
    if not separator:
        return True
    return expected_digest == _journal_content_digest(
        path, int(stat_result.st_size)
    )


def _journal_change_matches(path: Path, meta: dict[str, str]) -> bool:
    return _journal_change_stamp_matches(path, meta.get("journal_change_stamp"))


def _journal_anchor_matches(journal_path: Path, meta: dict[str, str]) -> bool:
    if not meta:
        return False
    try:
        expected_size = int(meta.get("journal_bytes", "-1"))
    except ValueError:
        return False
    if expected_size < 0 or not journal_path.exists():
        return expected_size == 0 and not journal_path.exists()
    try:
        actual_size = journal_path.stat().st_size
    except OSError:
        return False
    if actual_size != expected_size:
        return False
    head, tail = _read_file_anchors(journal_path, actual_size)
    return (
        _sha256(head) == meta.get("journal_head_sha256")
        and _sha256(tail) == meta.get("journal_tail_sha256")
        and _path_sha256(journal_path) == meta.get("journal_path_sha256")
    )


def _journal_prefix_anchor_matches(
    journal_path: Path,
    indexed_size: int,
    meta: dict[str, str],
) -> bool:
    """Check that bytes already indexed were not changed before a tail append."""
    if indexed_size <= 0:
        return True
    try:
        with journal_path.open("rb") as handle:
            handle.seek(max(0, indexed_size - 4096))
            anchor = handle.read(min(4096, indexed_size))
    except OSError:
        return False
    return _sha256(anchor) == meta.get("journal_tail_sha256")


def _read_file_anchors(path: Path, size: int) -> tuple[bytes, bytes]:
    if size <= 0 or not path.exists():
        return b"", b""
    try:
        with path.open("rb") as handle:
            head = handle.read(min(4096, size))
            handle.seek(max(0, size - 4096))
            tail = handle.read(min(4096, size))
            return head, tail
    except OSError as exc:
        raise JsonlWriterError(
            f"could not inspect JSONL writer journal {path.name!r}"
        ) from exc


def _discard_index_files(path: Path) -> None:
    for candidate in (
        path,
        path.with_name(f"{path.name}-journal"),
        path.with_name(f"{path.name}-wal"),
        path.with_name(f"{path.name}-shm"),
    ):
        try:
            candidate.unlink()
        except FileNotFoundError:
            continue
        except OSError as exc:
            raise JsonlWriterError(
                f"could not replace corrupt JSONL writer index {path.name!r}"
            ) from exc


def _next_sequence(records: list[dict[str, Any]]) -> int:
    sequences = [
        record.get("sequence")
        for record in records
        if record.get("event") == _STARTED
    ]
    return max(sequences, default=0) + 1


def _operation_records(records: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    operations: dict[str, dict[str, Any]] = {}
    sequences: set[int] = set()
    for record in records:
        transaction_id = record["transaction_id"]
        event = record["event"]
        if event == _STARTED:
            if transaction_id in operations:
                raise JsonlWriterError(
                    f"duplicate transaction start {transaction_id!r}"
                )
            sequence = record["sequence"]
            if sequence in sequences:
                raise JsonlWriterError(
                    f"duplicate transaction sequence {sequence!r}"
                )
            sequences.add(sequence)
            operations[transaction_id] = {"start": record, "state": "pending"}
            continue
        operation = operations.get(transaction_id)
        if operation is None:
            raise JsonlWriterError(
                f"journal {event} references unknown transaction {transaction_id!r}"
            )
        if operation["state"] != "pending":
            raise JsonlWriterError(
                f"transaction {transaction_id!r} has multiple terminal events"
            )
        if record["sequence"] != operation["start"]["sequence"]:
            raise JsonlWriterError(
                f"transaction {transaction_id!r} terminal sequence does not match start"
            )
        operation["state"] = event
    return operations


def _assert_operation_replay_matches(
    operation: dict[str, Any],
    *,
    record_sha256: str,
    identity_sha256: str,
    accepted: bool,
    operation_id: str,
) -> None:
    start = operation["start"]
    expected_operation = "append" if accepted else "quarantine"
    if (
        start.get("identity_sha256", start.get("record_sha256")) != identity_sha256
        or start.get("operation") != expected_operation
    ):
        raise JsonlWriterError(
            f"operation_id {operation_id!r} was reused for a different payload"
        )


def _validate_journal_record(record: dict[str, Any]) -> None:
    if record.get("schema") != JSONL_WRITER_SCHEMA:
        raise JsonlWriterError("unsupported JSONL writer journal schema")
    event = record.get("event")
    if not isinstance(event, str) or event not in {_STARTED, _COMMITTED, _ABORTED}:
        raise JsonlWriterError(f"unsupported JSONL writer journal event {event!r}")
    transaction_id = record.get("transaction_id")
    if not isinstance(transaction_id, str) or not _OPERATION_ID.fullmatch(transaction_id):
        raise JsonlWriterError("journal transaction_id is invalid")
    sequence = record.get("sequence")
    if not isinstance(sequence, int) or isinstance(sequence, bool) or sequence < 1:
        raise JsonlWriterError("journal sequence must be a positive integer")
    if event == _STARTED:
        operation = record.get("operation")
        if not isinstance(operation, str) or operation not in {
            "append", "quarantine", "repair"
        }:
            raise JsonlWriterError(
                "journal operation must be append, quarantine, or repair"
            )
        identity_sha256 = record.get("identity_sha256", record.get("record_sha256"))
        if not isinstance(identity_sha256, str) or not re.fullmatch(
            r"[0-9a-f]{64}", identity_sha256
        ):
            raise JsonlWriterError("journal identity_sha256 must be a SHA-256 hex digest")
        if not isinstance(record.get("repair_steps"), list):
            raise JsonlWriterError("journal repair_steps must be a list")
        if not isinstance(record.get("quarantine_lines"), list):
            raise JsonlWriterError("journal quarantine_lines must be a list")
        payload_file = record.get("payload_file")
        if payload_file is not None and (
            not isinstance(payload_file, str)
            or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,160}", payload_file)
        ):
            raise JsonlWriterError("journal payload_file is invalid")


def _unlink_quietly(path: Path) -> None:
    try:
        path.unlink()
    except FileNotFoundError:
        return
    except OSError:
        return
