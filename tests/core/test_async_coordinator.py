"""Offline tests for bounded asynchronous evaluation coordination.

Synchronization uses events and barriers with bounded timeouts; deadlines use
an injected clock. No test sleeps for timing or makes network or model calls.
"""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path
import tempfile
import threading

import pytest

from libreevolve.core.async_coordinator import (
    STATUS_CANCELLED,
    STATUS_EVALUATED,
    STATUS_FAILED,
    STATUS_TIMED_OUT,
    BoundedEvaluationCoordinator,
    CoordinatorClosed,
    EvaluationJob,
    EvaluationReceipt,
    QueueFull,
    program_database_admitter,
    workspace_digest,
)
from libreevolve.core.candidate import CandidateWorkspace
from libreevolve.core.config import Config
from libreevolve.core.database import ProgramDatabase
from libreevolve.core.evaluator import CascadeEvaluator, EvaluationResult
from libreevolve.problems.loader import Problem

WAIT = 5.0


def _result(score: float = 0.5) -> EvaluationResult:
    return EvaluationResult(fitness=score, metrics={"score": score}, is_valid=True)


def _job(index: int, code: str | None = None, **context) -> EvaluationJob:
    workspace = CandidateWorkspace.from_code(code if code is not None else f"x = {index}\n")
    return EvaluationJob(candidate_id=f"cand-{index}", workspace=workspace, context=context)


def _score_of(workspace: CandidateWorkspace) -> float:
    return float(workspace.code.split("=")[1]) / 10.0


class Gate:
    """Per-candidate release events so tests decide completion order."""

    def __init__(self) -> None:
        self.started: dict[str, threading.Event] = {}
        self.release: dict[str, threading.Event] = {}
        self._lock = threading.Lock()

    def _events(self, key: str) -> tuple[threading.Event, threading.Event]:
        with self._lock:
            return (
                self.started.setdefault(key, threading.Event()),
                self.release.setdefault(key, threading.Event()),
            )

    def evaluate(self, workspace: CandidateWorkspace, diff_error: object) -> EvaluationResult:
        started, release = self._events(workspace.code)
        started.set()
        assert release.wait(WAIT), "test gate was never released"
        return _result(_score_of(workspace))

    def wait_started(self, index: int) -> None:
        started, _ = self._events(f"x = {index}\n")
        assert started.wait(WAIT)

    def open(self, index: int) -> None:
        self._events(f"x = {index}\n")[1].set()


class FakeClock:
    def __init__(self) -> None:
        self.now = 100.0

    def __call__(self) -> float:
        return self.now


def test_evaluations_overlap_on_bounded_workers():
    barrier = threading.Barrier(2, timeout=WAIT)

    def evaluate(workspace, diff_error):
        barrier.wait()  # deadlocks (and times out) unless two run at once
        return _result()

    with BoundedEvaluationCoordinator(evaluate, worker_count=2, queue_capacity=2) as coord:
        coord.submit(_job(0))
        coord.submit(_job(1))
        done = coord.collect(wait=True, timeout=WAIT)
        done += coord.collect(wait=True, timeout=WAIT)
    assert [item.status for item in done] == [STATUS_EVALUATED, STATUS_EVALUATED]
    snapshot = coord.snapshot()
    assert snapshot["max_running_observed"] == 2
    assert snapshot["closed"] is True
    assert snapshot["distributed"] is False and snapshot["security_sandbox"] is False


def test_worker_concurrency_never_exceeds_worker_count():
    lock = threading.Lock()
    active = {"now": 0, "peak": 0}
    gate = Gate()

    def evaluate(workspace, diff_error):
        with lock:
            active["now"] += 1
            active["peak"] = max(active["peak"], active["now"])
        try:
            return gate.evaluate(workspace, diff_error)
        finally:
            with lock:
                active["now"] -= 1

    coord = BoundedEvaluationCoordinator(evaluate, worker_count=2, queue_capacity=4)
    for index in range(5):
        coord.submit(_job(index))
    gate.wait_started(0)
    gate.wait_started(1)
    assert coord.snapshot()["running_count"] == 2
    assert coord.snapshot()["queued_count"] == 3
    for index in range(5):
        gate.open(index)
    released = []
    while len(released) < 5:
        released += coord.collect(wait=True, timeout=WAIT)
    coord.close()
    assert active["peak"] == 2
    assert coord.snapshot()["max_running_observed"] == 2
    assert [item.sequence for item in released] == [0, 1, 2, 3, 4]


def test_admission_is_serialized_in_submission_order_despite_completion_order():
    gate = Gate()
    admitted = []

    def admit(completed):
        admitted.append(completed.sequence)
        return {"admitted": True, "program_id": completed.candidate_id}

    coord = BoundedEvaluationCoordinator(
        gate.evaluate, worker_count=3, queue_capacity=3, admit=admit
    )
    for index in range(3):
        coord.submit(_job(index))
    for index in range(3):
        gate.wait_started(index)
    for index, expected in ((2, [2]), (1, [2, 1])):
        gate.open(index)
        with coord._cv:  # wait for the worker report without sleeping
            assert coord._cv.wait_for(lambda: coord._completion_order == expected, WAIT)
    assert coord.collect() == []  # job 0 still running holds back 1 and 2
    assert admitted == []
    gate.open(0)
    released = coord.collect(wait=True, timeout=WAIT)
    snapshot = coord.close()
    assert [item.sequence for item in released] == [0, 1, 2]
    assert admitted == [0, 1, 2]
    assert [item.admission_order for item in released] == [0, 1, 2]
    assert released[1].admission == {"admitted": True, "program_id": "cand-1"}
    assert snapshot["completion_order"] == [2, 1, 0]
    assert snapshot["admission_order"] == [0, 1, 2]


def test_queue_backpressure_is_bounded():
    gate = Gate()
    coord = BoundedEvaluationCoordinator(gate.evaluate, worker_count=1, queue_capacity=1)
    coord.submit(_job(0))
    gate.wait_started(0)
    coord.submit(_job(1))
    with pytest.raises(QueueFull):
        coord.submit(_job(2), block=False)
    with pytest.raises(QueueFull):
        coord.submit(_job(2), timeout=0.01)
    assert coord.snapshot()["submitted_count"] == 2
    gate.open(0)
    gate.open(1)
    assert len(coord.collect(wait=True, timeout=WAIT)) >= 1
    coord.close()
    assert coord.snapshot()["max_queue_depth_observed"] == 1


def test_uncollected_backlog_rejects_submission_immediately():
    coord = BoundedEvaluationCoordinator(
        lambda ws, d: _result(), worker_count=1, queue_capacity=1, max_backlog=2
    )
    coord.submit(_job(0))
    coord.submit(_job(1))
    with pytest.raises(QueueFull, match="backlog"):
        coord.submit(_job(2))
    coord.close()
    assert [item.sequence for item in coord.collect()] == [0, 1]


def test_invalid_and_ambiguous_job_identity_is_rejected():
    coord = BoundedEvaluationCoordinator(lambda ws, d: _result(), worker_count=1, queue_capacity=4)
    workspace = CandidateWorkspace.from_code("x = 1\n")
    for bad in ("", "has space", "../escape", 7, None):
        with pytest.raises(ValueError):
            EvaluationJob(candidate_id=bad, workspace=workspace)
    with pytest.raises(ValueError):
        EvaluationJob(candidate_id="ok", workspace="x = 1")
    with pytest.raises(ValueError):
        coord.submit("not a job")
    coord.submit(EvaluationJob(candidate_id="same", workspace=workspace))
    with pytest.raises(ValueError, match="duplicate candidate_id"):
        coord.submit(EvaluationJob(candidate_id="same", workspace=workspace))
    coord.close()
    assert coord.snapshot()["submitted_count"] == 1


def test_stale_duplicate_and_mismatched_receipts_are_rejected():
    gate = Gate()
    coord = BoundedEvaluationCoordinator(gate.evaluate, worker_count=1, queue_capacity=4)
    ticket0 = coord.submit(_job(0))
    gate.wait_started(0)
    ticket1 = coord.submit(_job(1))  # queued behind job 0

    def receipt(ticket, **changes):
        base = EvaluationReceipt(
            sequence=ticket.sequence,
            candidate_id=ticket.candidate_id,
            workspace_sha256=ticket.workspace_sha256,
            attempt_token=ticket.attempt_token,
            status=STATUS_EVALUATED,
            worker_id="remote:test",
            result=_result(0.9),
        )
        return replace(base, **changes)

    assert coord.deliver({"sequence": 0}).reason == "invalid_receipt"
    assert coord.deliver(receipt(ticket0, result=None)).reason == "invalid_receipt"
    assert coord.deliver(receipt(ticket0, status="admitted")).reason == "invalid_receipt"
    assert coord.deliver(receipt(ticket0, sequence=99)).reason == "unknown_sequence"
    assert coord.deliver(receipt(ticket0, attempt_token="0" * 32)).reason == "attempt_token_mismatch"
    assert coord.deliver(receipt(ticket0, candidate_id="cand-1")).reason == "identity_mismatch"
    assert coord.deliver(receipt(ticket0, workspace_sha256="f" * 64)).reason == "identity_mismatch"
    assert coord.deliver(receipt(ticket1)).reason == "not_started"

    # A matching external receipt wins; the worker's own later receipt is a duplicate.
    assert coord.deliver(receipt(ticket0)).accepted is True
    gate.open(0)
    gate.wait_started(1)
    assert coord.cancel(ticket1.sequence) is True
    gate.open(1)
    coord.close()
    assert coord.deliver(receipt(ticket1)).reason == "stale_cancelled"

    released = coord.collect()
    assert [(item.sequence, item.status) for item in released] == [
        (0, STATUS_EVALUATED),
        (1, STATUS_CANCELLED),
    ]
    assert released[0].result.fitness == 0.9
    assert released[0].worker_id == "remote:test"
    reasons = [item["reason"] for item in coord.snapshot()["rejected_receipts"]]
    assert reasons.count("duplicate_receipt") == 1  # worker's late report for job 0
    assert reasons.count("stale_cancelled") == 2  # worker's report for job 1, then ours


def test_timeout_uses_injected_clock_and_rejects_late_receipt():
    clock = FakeClock()
    gate = Gate()
    admitted = []
    coord = BoundedEvaluationCoordinator(
        gate.evaluate,
        worker_count=2,
        queue_capacity=2,
        timeout_sec=30.0,
        clock=clock,
        admit=lambda completed: admitted.append(completed.sequence) or {},
    )
    coord.submit(_job(0))
    coord.submit(_job(1))
    gate.wait_started(0)
    gate.wait_started(1)
    gate.open(1)
    with coord._cv:
        assert coord._cv.wait_for(lambda: coord._completion_order == [1], WAIT)
    clock.now += 29.0
    assert coord.expire_overdue() == []
    clock.now += 1.0
    released = coord.collect(wait=True, timeout=WAIT)
    assert [(item.sequence, item.status) for item in released] == [
        (0, STATUS_TIMED_OUT),
        (1, STATUS_EVALUATED),
    ]
    assert released[0].result is None and released[0].error_type == "TimeoutError"
    assert admitted == [1]  # timed-out work never reaches the archive
    gate.open(0)
    snapshot = coord.close()
    assert snapshot["status_counts"][STATUS_TIMED_OUT] == 1
    assert [item["reason"] for item in snapshot["rejected_receipts"]] == ["stale_timed_out"]


def test_cancelled_queued_job_is_never_evaluated():
    gate = Gate()
    seen = []

    def evaluate(workspace, diff_error):
        seen.append(workspace.code)
        return gate.evaluate(workspace, diff_error)

    coord = BoundedEvaluationCoordinator(evaluate, worker_count=1, queue_capacity=2)
    coord.submit(_job(0))
    gate.wait_started(0)
    ticket = coord.submit(_job(1))
    assert coord.cancel(ticket.sequence) is True
    assert coord.cancel(ticket.sequence) is False
    gate.open(0)
    coord.close()
    released = coord.collect()
    assert [(item.sequence, item.status) for item in released] == [
        (0, STATUS_EVALUATED),
        (1, STATUS_CANCELLED),
    ]
    assert seen == ["x = 0\n"]


def test_close_with_cancel_pending_cancels_queued_and_blocks_new_work():
    gate = Gate()
    coord = BoundedEvaluationCoordinator(gate.evaluate, worker_count=1, queue_capacity=3)
    for index in range(3):
        coord.submit(_job(index))
    gate.wait_started(0)
    gate.open(0)
    snapshot = coord.close(cancel_pending=True)
    assert snapshot["status_counts"][STATUS_CANCELLED] == 3
    assert snapshot["running_count"] == 0 and snapshot["queued_count"] == 0
    with pytest.raises(CoordinatorClosed):
        coord.submit(_job(9))
    assert [item.status for item in coord.collect()] == [STATUS_CANCELLED] * 3


def test_evaluator_errors_become_failed_jobs_and_workers_survive():
    def evaluate(workspace, diff_error):
        if "boom" in workspace.code:
            raise RuntimeError("validator crashed")
        if "wrong" in workspace.code:
            return 0.5
        return _result()

    coord = BoundedEvaluationCoordinator(
        evaluate, worker_count=1, queue_capacity=3, admit=lambda c: {"ok": True}
    )
    coord.submit(_job(0, "boom = 1\n"))
    coord.submit(_job(1, "wrong = 1\n"))
    coord.submit(_job(2))
    coord.close()
    released = coord.collect()
    assert [(item.status, item.error_type) for item in released] == [
        (STATUS_FAILED, "RuntimeError"),
        (STATUS_FAILED, "TypeError"),
        (STATUS_EVALUATED, None),
    ]
    assert [item.admission for item in released] == [None, None, {"ok": True}]


def test_non_exception_base_exception_is_preserved_in_order():
    interrupt = KeyboardInterrupt("stop requested")

    def evaluate(workspace, diff_error):
        if "x = 1" in workspace.code:
            raise interrupt
        return _result()

    coord = BoundedEvaluationCoordinator(evaluate, worker_count=1, queue_capacity=3)
    for index in range(3):
        coord.submit(_job(index))
    coord.close()
    with pytest.raises(KeyboardInterrupt) as caught:
        coord.collect()
    assert caught.value is interrupt
    # Job 0 was released before the interrupt; it is returned with job 2 next time.
    assert coord.snapshot()["admission_order"] == [0, 1]
    assert [item.sequence for item in coord.collect()] == [0, 2]


def test_admit_failure_propagates_and_keeps_head_for_retry():
    calls = []

    def admit(completed):
        calls.append(completed.sequence)
        if len(calls) == 1:
            raise OSError("history write failed")
        return {"admitted": True}

    coord = BoundedEvaluationCoordinator(
        lambda ws, d: _result(), worker_count=1, queue_capacity=2, admit=admit
    )
    coord.submit(_job(0))
    coord.submit(_job(1))
    coord.close()
    with pytest.raises(OSError, match="history write failed"):
        coord.collect()
    assert coord.snapshot()["admission_order"] == []
    released = coord.collect()
    assert [item.sequence for item in released] == [0, 1]
    assert calls == [0, 0, 1]


def test_items_released_before_an_admit_failure_are_returned_next_call():
    calls = []

    def admit(completed):
        calls.append(completed.sequence)
        if completed.sequence == 1 and calls.count(1) == 1:
            raise OSError("disk full")
        if completed.sequence == 2:
            return "not a dict"
        return {"admitted": True}

    coord = BoundedEvaluationCoordinator(
        lambda ws, d: _result(), worker_count=1, queue_capacity=4, admit=admit
    )
    for index in range(4):
        coord.submit(_job(index))
    coord.close()
    with pytest.raises(OSError):
        coord.collect()
    with pytest.raises(TypeError, match="admit must return"):
        coord.collect()
    released = coord.collect()
    assert [item.sequence for item in released] == [0, 1, 2, 3]
    assert released[2].admission is None
    assert calls == [0, 1, 1, 2, 3]  # job 2 is not re-admitted after a bad return


def test_constructor_bounds_are_validated():
    evaluate = lambda ws, d: _result()  # noqa: E731
    for kwargs in (
        {"worker_count": 0, "queue_capacity": 1},
        {"worker_count": 65, "queue_capacity": 1},
        {"worker_count": True, "queue_capacity": 1},
        {"worker_count": 1, "queue_capacity": 0},
        {"worker_count": 1, "queue_capacity": 1, "timeout_sec": 0},
        {"worker_count": 1, "queue_capacity": 1, "timeout_sec": float("inf")},
        {"worker_count": 2, "queue_capacity": 1, "max_backlog": 1},
    ):
        with pytest.raises(ValueError):
            BoundedEvaluationCoordinator(evaluate, **kwargs)
    with pytest.raises(ValueError):
        BoundedEvaluationCoordinator("nope", worker_count=1, queue_capacity=1)


def test_workspace_digest_is_content_addressed():
    a = CandidateWorkspace.from_code("x = 1\n")
    b = CandidateWorkspace.from_code("x = 1\n")
    c = CandidateWorkspace.from_code("x = 2\n")
    assert workspace_digest(a) == workspace_digest(b)
    assert workspace_digest(a) != workspace_digest(c)
    assert len(workspace_digest(a)) == 64


def _objective_schema() -> dict:
    return {
        "metrics": [
            {
                "name": "score",
                "primary": True,
                "direction": "maximize",
                "bounds": [0.0, 1.0],
            }
        ],
        "primary_metric": "score",
        "primary_bounds": [0.0, 1.0],
        "metric_count": 1,
    }


def test_program_database_admission_through_real_contracts():
    """Wire to ProgramDatabase.admit and CascadeEvaluator.evaluate.

    The diff-error path of CascadeEvaluator returns a synthetic invalid result
    without starting a validator subprocess, so this stays fast and offline.
    """

    tmpdir = tempfile.mkdtemp()
    db = ProgramDatabase(
        Config(log_dir=tmpdir, problem_name="t"), objective_schema=_objective_schema()
    )
    problem = Problem(
        name="t",
        task_description="t",
        metrics=[{"name": "score", "primary": True, "bounds": [0.0, 1.0]}],
        primary_metric="score",
        primary_bounds=(0.0, 1.0),
        validate_path=Path("validate.py"),
        initial_programs=["x = 0\n"],
        problem_dir=Path(tmpdir),
    )
    cascade = CascadeEvaluator(problem)
    gate = Gate()

    def evaluate(workspace, diff_error):
        if diff_error is not None:
            return cascade.evaluate(workspace, diff_error)
        return gate.evaluate(workspace, diff_error)

    coord = BoundedEvaluationCoordinator(
        evaluate,
        worker_count=3,
        queue_capacity=3,
        admit=program_database_admitter(db, threshold=0.0),
    )
    coord.submit(_job(3, generation=1, metadata={"note": "first"}))
    coord.submit(
        EvaluationJob(
            candidate_id="cand-bad",
            workspace=CandidateWorkspace.from_code("x = 5\n"),
            diff_error="SEARCH block did not match",
        )
    )
    coord.submit(_job(7, generation=1))
    gate.wait_started(3)
    gate.wait_started(7)
    gate.open(7)
    with coord._cv:
        assert coord._cv.wait_for(lambda: len(coord._completion_order) == 2, WAIT)
    assert coord.collect() == []
    assert db.all_programs() == []
    gate.open(3)
    released = coord.collect(wait=True, timeout=WAIT)
    coord.close()

    assert [item.candidate_id for item in released] == ["cand-3", "cand-bad", "cand-7"]
    assert [item.admission["program_id"] for item in released] == [
        "cand-3",
        "cand-bad",
        "cand-7",
    ]
    assert released[1].admission["admitted"] is False
    assert released[1].admission["reason"] == "invalid_evaluation"
    assert released[0].admission["admitted"] is True
    assert db.best().id == "cand-7"
    sequences = [
        p.metadata["async_evaluation"]["sequence"]
        for p in db.all_programs()
        if "async_evaluation" in p.metadata
    ]
    assert sorted(sequences) == sequences
