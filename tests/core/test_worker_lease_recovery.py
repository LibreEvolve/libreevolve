"""Worker lease, heartbeat and crash-recovery tests (issue #354).

The manager tests use an injected integer clock. The process tests start real
worker processes and crash them with ``os._exit``, a hard kill (SIGKILL on
POSIX, TerminateProcess on Windows) or SIGSTOP/SIGCONT where available. Each
worker publishes one receipt per physical evaluation, so the
dispatch caps are checked against what the workers actually ran.

Tests wait on observable state (lease table, receipts) with bounded
deadlines rather than fixed sleeps. Nothing here makes network or model calls.
"""

from __future__ import annotations

import errno
import json
import os
from pathlib import Path
import signal
import tempfile
import time

import pytest

from libreevolve.core.worker_pool import (
    EVENT_LEASE_RECOVERED,
    EVENT_RESULT_ADMITTED,
    EVENT_RESULT_FENCED,
    FENCE_ALREADY_COMPLETED,
    FENCE_LEASE_EXPIRED,
    FENCE_NOT_LEASED,
    FENCE_STALE_GENERATION,
    FENCE_UNKNOWN_WORK,
    FENCE_WRONG_WORKER,
    LOST_DISPATCH_BUDGET,
    LOST_MAX_ATTEMPTS,
    OUTCOME_LOST,
    OUTCOME_REQUEUED,
    RECOVERY_LEASE_EXPIRED,
    RECOVERY_WORKER_DEAD,
    STATUS_EVALUATED,
    STATUS_FAILED,
    WORKER_LEASE_EVENT_SCHEMA,
    ProcessWorkerPool,
    WorkerLeaseManager,
    WorkerTask,
    validate_worker_pool_report,
)


NS = 1_000_000_000
CHILD_GATE_LIMIT_SECONDS = 60.0


# ------------------------------------------------------------ worker callable


def _record_start(payload: dict, task: WorkerTask) -> None:
    # Concurrent O_APPEND writes can overwrite each other on Windows. Give
    # every invocation its own file, even if an attempt runs twice. Publish
    # only after close so a polling parent never reads a partial receipt.
    log = Path(payload["log"])
    line = f"{task.work_id} {task.attempt} {task.generation} {os.getpid()}\n"
    prefix = f"{log.name}-{time.monotonic_ns():020d}-{os.getpid()}-"
    with tempfile.NamedTemporaryFile(
        mode="w", encoding="ascii", dir=log.parent, prefix=prefix, suffix=".pending", delete=False
    ) as receipt:
        receipt.write(line)
        receipt.flush()
        os.fsync(receipt.fileno())
    pending = Path(receipt.name)
    pending.rename(pending.with_suffix(".start"))


def _wait_for_gate(gate: str) -> bool:
    deadline = time.monotonic() + CHILD_GATE_LIMIT_SECONDS
    while time.monotonic() < deadline:
        if os.path.exists(gate):
            return True
        time.sleep(0.01)
    return False


def evaluate_fixture(task: WorkerTask) -> dict:
    """Module-level so the spawn start method can pickle it by reference."""
    payload = task.payload
    _record_start(payload, task)
    mode = payload.get("mode", "ok")
    if mode == "exit_first" and task.attempt == 1:
        os._exit(17)
    if mode == "exit_always":
        os._exit(17)
    if mode == "raise":
        raise ValueError("fixture evaluation failure")
    if mode in ("block_first", "stall_first") and task.attempt == 1:
        _wait_for_gate(payload["gate"])
    return {"work_id": task.work_id, "attempt": task.attempt, "pid": os.getpid(),
            "score": payload.get("score", 1.0)}


def _evidence(path: Path) -> list[tuple[str, int]]:
    rows = []
    for receipt in sorted(path.parent.glob(f"{path.name}-*.start")):
        # A freshly renamed file can briefly be unavailable for reading on Windows.
        # Retry only access-denied reads, and surface the original error on expiry.
        deadline = time.monotonic() + 1.0
        while True:
            try:
                line = receipt.read_text(encoding="ascii")
                break
            except PermissionError as exc:
                remaining = deadline - time.monotonic()
                if exc.errno != errno.EACCES or remaining <= 0:
                    raise
                time.sleep(min(0.01, remaining))
        work_id, attempt, _generation, _pid = line.split()
        rows.append((work_id, int(attempt)))
    return rows


def test_evidence_retries_transient_permission_error_without_losing_rows(tmp_path, monkeypatch):
    log = tmp_path / "evaluations.log"
    first = tmp_path / "evaluations.log-1.start"
    second = tmp_path / "evaluations.log-2.start"
    first.write_text("a 1 0 123\n", encoding="ascii")
    second.write_text("a 1 0 124\n", encoding="ascii")
    read_text = Path.read_text
    calls = []

    def flaky_read(path, *args, **kwargs):
        calls.append(path)
        if path == second and calls.count(second) == 1:
            raise PermissionError(errno.EACCES, "sharing violation", str(path))
        return read_text(path, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", flaky_read)
    monkeypatch.setattr(time, "sleep", lambda _: None)
    assert _evidence(log) == [("a", 1), ("a", 1)]
    assert calls == [first, second, second]


def test_evidence_surfaces_persistent_permission_error(tmp_path, monkeypatch):
    log = tmp_path / "evaluations.log"
    receipt = tmp_path / "evaluations.log-1.start"
    receipt.touch()
    error = PermissionError(errno.EACCES, "sharing violation", str(receipt))
    clock = [0.0]
    calls = []

    def fail_read(path, *args, **kwargs):
        calls.append(path)
        raise error

    monkeypatch.setattr(Path, "read_text", fail_read)
    monkeypatch.setattr(time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(time, "sleep", lambda duration: clock.__setitem__(0, clock[0] + duration))
    with pytest.raises(PermissionError) as caught:
        _evidence(log)
    assert caught.value is error
    assert 1 < len(calls) < 1000
    assert 0 < clock[0] <= 2


def test_evidence_does_not_retry_unrelated_errors(tmp_path, monkeypatch):
    log = tmp_path / "evaluations.log"
    receipt = tmp_path / "evaluations.log-1.start"
    receipt.touch()
    error = PermissionError(errno.EPERM, "different failure", str(receipt))
    calls = []

    def fail_read(path, *args, **kwargs):
        calls.append(path)
        raise error

    monkeypatch.setattr(Path, "read_text", fail_read)
    with pytest.raises(PermissionError) as caught:
        _evidence(log)
    assert caught.value is error
    assert calls == [receipt]


def test_evidence_rejects_malformed_receipt(tmp_path):
    log = tmp_path / "evaluations.log"
    (tmp_path / "evaluations.log-1.start").write_text("incomplete", encoding="ascii")
    with pytest.raises(ValueError):
        _evidence(log)


def _poll_until(pool: ProcessWorkerPool, predicate, *, timeout: float = 60.0) -> None:
    deadline = time.monotonic() + timeout
    while not predicate():
        if time.monotonic() > deadline:
            raise AssertionError(f"condition not reached: {pool.report()}")
        pool.poll(0.05)


def _hard_kill(pid: int) -> None:
    if hasattr(signal, "SIGKILL"):
        os.kill(pid, signal.SIGKILL)
    else:  # Windows: os.kill with SIGTERM calls TerminateProcess
        os.kill(pid, signal.SIGTERM)


class _Archive:
    def __init__(self) -> None:
        self.rows: list[tuple[str, str, object, int]] = []

    def __call__(self, work_id: str, status: str, result: object, sequence: int) -> None:
        self.rows.append((work_id, status, result, sequence))

    def assert_exactly_once(self) -> None:
        ids = [row[0] for row in self.rows]
        assert len(ids) == len(set(ids)), f"admitted twice: {ids}"
        assert [row[3] for row in self.rows] == list(range(len(self.rows)))


# ----------------------------------------------------------- manager (clock)


class FakeClock:
    def __init__(self) -> None:
        self.now = 1_000

    def __call__(self) -> int:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += int(seconds * NS)


def _manager(clock: FakeClock, **overrides) -> WorkerLeaseManager:
    options = {"ttl_seconds": 1.0, "max_attempts_per_item": 3, "max_dispatches": 10,
               "clock": clock}
    options.update(overrides)
    return WorkerLeaseManager(**options)


def test_heartbeat_renews_and_completion_admits_once():
    clock = FakeClock()
    manager = _manager(clock)
    manager.add("a", {"x": 1})
    grant = manager.claim("w0")
    assert grant is not None and grant.generation == 0 and grant.attempt == 1
    for _ in range(5):
        clock.advance(0.6)
        assert manager.heartbeat("a", 0, "w0")
    assert manager.reap_expired() == []
    first = manager.complete("a", 0, "w0", {"score": 2})
    assert first.accepted and first.admission_sequence == 0
    again = manager.complete("a", 0, "w0", {"score": 2})
    assert not again.accepted and again.reason == FENCE_ALREADY_COMPLETED
    report = manager.report()
    validate_worker_pool_report(report)
    assert report["physical_dispatches"] == 1 and report["completed"] == 1
    assert report["fenced_results"] == 1 and report["heartbeats_accepted"] == 5


def test_expired_lease_is_recovered_exactly_once_and_late_result_fenced():
    clock = FakeClock()
    manager = _manager(clock)
    manager.add("a")
    manager.claim("w0")
    clock.advance(1.0)  # expiry is exclusive: now == expires_at is expired
    assert not manager.heartbeat("a", 0, "w0")
    events = manager.reap_expired()
    assert [(e.reason, e.outcome) for e in events] == [(RECOVERY_LEASE_EXPIRED, OUTCOME_REQUEUED)]
    assert manager.reap_expired() == []  # never recovered twice
    late = manager.complete("a", 0, "w0", "late")
    assert not late.accepted and late.reason == FENCE_NOT_LEASED
    retry = manager.claim("w1")
    assert retry is not None and retry.generation == 1 and retry.attempt == 2
    assert manager.complete("a", 0, "w0", "late").reason == FENCE_STALE_GENERATION
    assert manager.complete("a", 1, "w0", "x").reason == FENCE_WRONG_WORKER
    assert manager.complete("a", 1, "w1", "ok").accepted
    report = manager.report()
    validate_worker_pool_report(report)
    assert report["uncertain_evaluations_charged"] == 1
    assert report["completed"] == 1 and report["physical_dispatches"] == 2
    assert manager.results() == {"a": (STATUS_EVALUATED, "ok")}


def test_result_after_expiry_but_before_reap_is_fenced():
    clock = FakeClock()
    manager = _manager(clock)
    manager.add("a")
    manager.claim("w0")
    clock.advance(1.5)
    decision = manager.complete("a", 0, "w0", "late")
    assert not decision.accepted and decision.reason == FENCE_LEASE_EXPIRED
    assert [e.outcome for e in manager.reap_expired()] == [OUTCOME_REQUEUED]
    validate_worker_pool_report(manager.report())


def test_dead_worker_revocation_then_attempt_cap_marks_lost():
    clock = FakeClock()
    manager = _manager(clock, max_attempts_per_item=2)
    manager.add("a")
    manager.claim("w0")
    first = manager.revoke_worker("w0")
    assert [(e.reason, e.outcome) for e in first] == [(RECOVERY_WORKER_DEAD, OUTCOME_REQUEUED)]
    assert manager.revoke_worker("w0") == []
    manager.claim("w1")
    second = manager.revoke_worker("w1")
    assert second[0].outcome == OUTCOME_LOST and second[0].lost_reason == LOST_MAX_ATTEMPTS
    assert manager.claim("w2") is None
    assert manager.done
    report = manager.report()
    validate_worker_pool_report(report)
    assert report["lost_reasons"] == {"a": LOST_MAX_ATTEMPTS}
    assert report["uncertain_evaluations_charged"] == 2


def test_dispatch_budget_caps_claims_and_resolves_pending_as_lost():
    clock = FakeClock()
    manager = _manager(clock, max_dispatches=2)
    for work_id in ("a", "b", "c"):
        manager.add(work_id)
    assert manager.claim("w0") is not None
    assert manager.claim("w1") is not None
    assert manager.claim("w2") is None
    report = manager.report()
    assert report["lost_reasons"] == {"c": LOST_DISPATCH_BUDGET}
    clock.advance(2.0)
    events = manager.reap_expired()
    assert {e.lost_reason for e in events} == {LOST_DISPATCH_BUDGET}
    assert manager.done
    report = manager.report()
    validate_worker_pool_report(report)
    assert report["physical_dispatches"] == 2


def test_max_lease_lifetime_bounds_heartbeat_extension():
    clock = FakeClock()
    manager = _manager(clock, max_lease_lifetime_seconds=2.0)
    manager.add("a")
    manager.claim("w0")
    accepted = 0
    for _ in range(10):
        clock.advance(0.5)
        accepted += manager.heartbeat("a", 0, "w0")
    assert accepted == 3  # at 0.5, 1.0, 1.5; expired from 2.0 on
    assert [e.reason for e in manager.reap_expired()] == [RECOVERY_LEASE_EXPIRED]


def test_unknown_and_malformed_completions_are_fenced_not_admitted():
    clock = FakeClock()
    manager = _manager(clock)
    manager.add("a")
    manager.claim("w0")
    assert manager.complete("zzz", 0, "w0", 1).reason == FENCE_UNKNOWN_WORK
    assert manager.complete("a", True, "w0", 1).reason == FENCE_STALE_GENERATION
    with pytest.raises(ValueError):
        manager.complete("a", 0, "w0", 1, status="bogus")
    assert manager.report()["completed"] == 0


def test_journal_records_failure_receipts(tmp_path):
    clock = FakeClock()
    journal = tmp_path / "worker_lease_events.jsonl"
    manager = _manager(clock, journal_path=journal, max_attempts_per_item=1)
    manager.add("a")
    manager.add("b")
    manager.claim("w0")
    manager.claim("w1")
    manager.complete("b", 0, "w1", {"score": 1})
    manager.revoke_worker("w0")
    manager.complete("a", 0, "w0", "late")
    rows = [json.loads(line) for line in journal.read_text(encoding="utf-8").splitlines()]
    assert all(row["record_schema"] == WORKER_LEASE_EVENT_SCHEMA for row in rows)
    assert [row["event_index"] for row in rows] == list(range(len(rows)))
    kinds = [row["kind"] for row in rows]
    assert kinds.count(EVENT_RESULT_ADMITTED) == 1
    assert kinds.count(EVENT_RESULT_FENCED) == 1
    recovered = [row for row in rows if row["kind"] == EVENT_LEASE_RECOVERED]
    assert recovered[0]["reason"] == RECOVERY_WORKER_DEAD
    assert recovered[0]["lost_reason"] == LOST_MAX_ATTEMPTS
    assert rows == manager.events


@pytest.mark.parametrize("kwargs", [
    {"ttl_seconds": 0}, {"ttl_seconds": float("nan")}, {"max_dispatches": 0},
    {"max_attempts_per_item": True}, {"max_lease_lifetime_seconds": 0.5},
])
def test_manager_rejects_invalid_configuration(kwargs):
    with pytest.raises(ValueError):
        _manager(FakeClock(), **kwargs)


def test_report_validator_rejects_unbalanced_accounting():
    manager = _manager(FakeClock())
    manager.add("a")
    manager.claim("w0")
    report = manager.report()
    validate_worker_pool_report(report)
    with pytest.raises(ValueError):
        validate_worker_pool_report({**report, "active_leases": 0})
    with pytest.raises(ValueError):
        validate_worker_pool_report({**report, "physical_dispatches": 99})


# ------------------------------------------------------------- real processes


def _pool(manager: WorkerLeaseManager, archive: _Archive, **overrides) -> ProcessWorkerPool:
    options = {"manager": manager, "workers": 2, "heartbeat_interval_seconds": 0.1,
               "on_admit": archive}
    options.update(overrides)
    return ProcessWorkerPool(evaluate_fixture, **options)


def test_os_exit_crash_is_redispatched_and_completes(tmp_path):
    log = tmp_path / "evaluations.log"
    manager = WorkerLeaseManager(ttl_seconds=5.0, max_attempts_per_item=3, max_dispatches=6)
    manager.add("crash", {"log": str(log), "mode": "exit_first"})
    for index in range(3):
        manager.add(f"ok-{index}", {"log": str(log)})
    manager.add("fails", {"log": str(log), "mode": "raise"})
    archive = _Archive()
    with _pool(manager, archive) as pool:
        report = pool.run(timeout_seconds=120)
    validate_worker_pool_report(report)
    archive.assert_exactly_once()
    evidence = _evidence(log)
    assert len(evidence) == report["physical_dispatches"] <= 6
    assert evidence.count(("crash", 1)) == 1 and evidence.count(("crash", 2)) == 1
    assert report["states"]["completed"] == 5 and report["lost"] == 0
    assert report["recoveries"][RECOVERY_WORKER_DEAD] >= 1
    assert report["process_pool"]["worker_deaths"] >= 1
    results = manager.results()
    assert results["crash"][1]["attempt"] == 2
    assert results["fails"][0] == STATUS_FAILED
    assert {row[0] for row in archive.rows} == {"crash", "ok-0", "ok-1", "ok-2", "fails"}


def test_external_hard_kill_mid_evaluation_recovers(tmp_path):
    log = tmp_path / "evaluations.log"
    manager = WorkerLeaseManager(ttl_seconds=5.0, max_attempts_per_item=2, max_dispatches=4)
    manager.add("victim", {"log": str(log), "mode": "block_first",
                           "gate": str(tmp_path / "never")})
    manager.add("bystander", {"log": str(log)})
    archive = _Archive()
    with _pool(manager, archive) as pool:
        _poll_until(pool, lambda: ("victim", 1) in _evidence(log)
                    and "victim" in pool.active_leases())
        lease = pool.active_leases()["victim"]
        assert lease.pid is not None
        _hard_kill(lease.pid)
        report = pool.run(timeout_seconds=120)
    validate_worker_pool_report(report)
    archive.assert_exactly_once()
    evidence = _evidence(log)
    assert evidence.count(("victim", 1)) == 1 and evidence.count(("victim", 2)) == 1
    assert len(evidence) == report["physical_dispatches"] <= 4
    assert report["recoveries"][RECOVERY_WORKER_DEAD] == 1
    assert report["uncertain_evaluations_charged"] == 1
    assert manager.results()["victim"][1]["attempt"] == 2


def test_always_crashing_item_is_bounded_and_marked_lost(tmp_path):
    log = tmp_path / "evaluations.log"
    manager = WorkerLeaseManager(ttl_seconds=5.0, max_attempts_per_item=3, max_dispatches=5)
    manager.add("doomed", {"log": str(log), "mode": "exit_always"})
    manager.add("fine", {"log": str(log)})
    archive = _Archive()
    with _pool(manager, archive) as pool:
        report = pool.run(timeout_seconds=120)
    validate_worker_pool_report(report)
    archive.assert_exactly_once()
    evidence = _evidence(log)
    assert evidence.count(("doomed", 1)) + evidence.count(("doomed", 2)) \
        + evidence.count(("doomed", 3)) == 3
    assert not any(work == "doomed" and attempt > 3 for work, attempt in evidence)
    assert len(evidence) == report["physical_dispatches"] <= 5
    assert report["lost_reasons"] == {"doomed": LOST_MAX_ATTEMPTS}
    assert [row[0] for row in archive.rows] == ["fine"]


def test_dispatch_cap_holds_when_every_worker_crashes(tmp_path):
    log = tmp_path / "evaluations.log"
    manager = WorkerLeaseManager(ttl_seconds=5.0, max_attempts_per_item=3, max_dispatches=4)
    for index in range(3):
        manager.add(f"doomed-{index}", {"log": str(log), "mode": "exit_always"})
    archive = _Archive()
    with _pool(manager, archive, workers=3) as pool:
        report = pool.run(timeout_seconds=120)
    validate_worker_pool_report(report)
    assert archive.rows == []
    evidence = _evidence(log)
    assert len(evidence) == report["physical_dispatches"] == 4
    assert sorted(evidence) == sorted(
        (work_id, attempt)
        for work_id, count in report["attempts"].items()
        for attempt in range(1, count + 1)
    )
    assert report["lost"] == 3 and report["uncertain_evaluations_charged"] == 4
    assert set(report["lost_reasons"].values()) <= {LOST_DISPATCH_BUDGET, LOST_MAX_ATTEMPTS}


def test_hung_worker_with_live_heartbeat_is_killed_at_lease_lifetime(tmp_path):
    log = tmp_path / "evaluations.log"
    manager = WorkerLeaseManager(ttl_seconds=1.0, max_attempts_per_item=2, max_dispatches=3,
                                 max_lease_lifetime_seconds=2.0)
    manager.add("hang", {"log": str(log), "mode": "block_first",
                         "gate": str(tmp_path / "never")})
    archive = _Archive()
    with _pool(manager, archive, workers=1) as pool:
        report = pool.run(timeout_seconds=120)
    validate_worker_pool_report(report)
    archive.assert_exactly_once()
    assert report["recoveries"][RECOVERY_LEASE_EXPIRED] == 1
    assert report["process_pool"]["killed_on_expiry"] == 1
    assert report["heartbeats_accepted"] >= 1
    assert _evidence(log) == [("hang", 1), ("hang", 2)]


@pytest.mark.skipif(not hasattr(signal, "SIGSTOP"), reason="needs SIGSTOP/SIGCONT")
def test_stopped_worker_late_result_is_fenced_not_double_counted(tmp_path):
    log = tmp_path / "evaluations.log"
    gate = tmp_path / "gate"
    manager = WorkerLeaseManager(ttl_seconds=1.0, max_attempts_per_item=3, max_dispatches=3)
    manager.add("stall", {"log": str(log), "mode": "stall_first", "gate": str(gate)})
    archive = _Archive()
    with _pool(manager, archive, kill_on_expiry=False) as pool:
        _poll_until(pool, lambda: ("stall", 1) in _evidence(log)
                    and "stall" in pool.active_leases())
        stopped_pid = pool.active_leases()["stall"].pid
        assert stopped_pid is not None
        os.kill(stopped_pid, signal.SIGSTOP)
        try:
            _poll_until(pool, lambda: manager.done)
            assert manager.results()["stall"][1]["attempt"] == 2
            gate.touch()
        finally:
            os.kill(stopped_pid, signal.SIGCONT)
        _poll_until(pool, lambda: manager.report()["fenced_results"] == 1)
        report = pool.report()
    validate_worker_pool_report(report)
    archive.assert_exactly_once()
    assert [row[0] for row in archive.rows] == ["stall"]
    assert archive.rows[0][2]["attempt"] == 2
    assert report["recoveries"][RECOVERY_LEASE_EXPIRED] == 1
    assert report["process_pool"]["killed_on_expiry"] == 0
    assert _evidence(log) == [("stall", 1), ("stall", 2)]
    fenced = [e for e in manager.events if e["kind"] == EVENT_RESULT_FENCED]
    assert len(fenced) == 1 and fenced[0]["generation"] == 0


def test_pool_rejects_heartbeat_interval_too_close_to_ttl():
    manager = WorkerLeaseManager(ttl_seconds=1.0, max_attempts_per_item=1, max_dispatches=1)
    with pytest.raises(ValueError):
        ProcessWorkerPool(evaluate_fixture, manager=manager, workers=1,
                          heartbeat_interval_seconds=0.6)
    with pytest.raises(ValueError):
        ProcessWorkerPool(evaluate_fixture, manager=manager, workers=0,
                          heartbeat_interval_seconds=0.1)


def test_empty_pool_run_finishes_without_dispatch():
    manager = WorkerLeaseManager(ttl_seconds=1.0, max_attempts_per_item=1, max_dispatches=1)
    with ProcessWorkerPool(evaluate_fixture, manager=manager, workers=1,
                           heartbeat_interval_seconds=0.1) as pool:
        report = pool.run(timeout_seconds=30)
    assert report["physical_dispatches"] == 0
