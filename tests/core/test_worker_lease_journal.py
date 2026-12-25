"""Regression tests for single-owner worker journals and lease identifiers."""

from concurrent.futures import ThreadPoolExecutor
import json
from threading import Barrier

import pytest

from libreevolve.core.jsonl_writer import JsonlWriter
from libreevolve.core.worker_pool import WorkerLeaseManager, validate_worker_pool_report


def _manager(path):
    return WorkerLeaseManager(ttl_seconds=1, max_attempts_per_item=2, max_dispatches=2,
                              clock=lambda: 0, journal_path=path)


def test_completed_journal_cannot_be_reused_or_modified(tmp_path):
    path = tmp_path / "events.jsonl"
    manager = _manager(path)
    manager.add("square")
    manager.claim("west")
    assert manager.complete("square", 0, "west", 4).accepted
    assert [json.loads(line) for line in path.read_text().splitlines()] == manager.events
    before = {p: p.read_bytes() for p in tmp_path.rglob("*") if p.is_file()}
    with pytest.raises(ValueError, match="journal_path must be a fresh path"):
        _manager(path)
    assert {p: p.read_bytes() for p in tmp_path.rglob("*") if p.is_file()} == before


def test_only_one_manager_can_reserve_an_empty_journal(tmp_path):
    path = tmp_path / "nested" / "events.jsonl"
    barrier = Barrier(2)

    def reserve():
        barrier.wait(timeout=10)
        try:
            return _manager(path)
        except ValueError as exc:
            assert "journal_path must be a fresh path" in str(exc)
            return None

    with ThreadPoolExecutor(max_workers=2) as executor:
        futures = [executor.submit(reserve) for _ in range(2)]
        managers = [future.result() for future in futures]
    assert managers.count(None) == 1
    assert path.read_bytes() == b""
    with pytest.raises(ValueError, match="journal_path must be a fresh path"):
        _manager(path)
    owner = next(m for m in managers if m is not None)
    owner.add("square")
    owner.claim("west")
    assert owner.revoke_worker("west")[0].outcome == "requeued"
    owner.claim("east")
    assert owner.complete("square", 1, "east", 4).accepted
    validate_worker_pool_report(owner.report())
    assert [json.loads(line) for line in path.read_text().splitlines()] == owner.events


@pytest.mark.parametrize("kind", ["transaction", "spool", "index", "-journal", "-wal", "-shm"])
def test_orphaned_writer_state_is_preserved(tmp_path, kind):
    path = tmp_path / "events.jsonl"
    writer = JsonlWriter(path)
    if kind == "transaction":
        evidence = writer.transaction_path
    elif kind == "spool":
        writer.spool_directory.mkdir()
        evidence = writer.spool_directory / "payload"
    elif kind == "index":
        evidence = writer.index_path
    else:
        evidence = writer.index_path.with_name(writer.index_path.name + kind)
    evidence.write_bytes(b"earlier run")
    with pytest.raises(ValueError, match="journal_path must be a fresh path"):
        _manager(path)
    assert not path.exists()
    assert evidence.read_bytes() == b"earlier run"


def test_newline_identifiers_rejected_before_enqueue_or_dispatch(tmp_path):
    path = tmp_path / "events.jsonl"
    manager = _manager(path)
    with pytest.raises(ValueError, match="work_id"):
        manager.add("tile\n")
    assert manager.report()["work_items"] == 0
    manager.add("tile")
    before = manager.report()
    with pytest.raises(ValueError, match="worker_id"):
        manager.claim("west\n")
    assert manager.report() == before
    assert manager.events == [] and path.read_bytes() == b""
    assert manager.claim("west").attempt == 1
    assert manager.complete("tile", 0, "west", 1).accepted
    validate_worker_pool_report(manager.report())
