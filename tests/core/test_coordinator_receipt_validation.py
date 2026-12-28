"""Malformed receipts must not interfere with the real worker's ordered results."""

from dataclasses import replace
import threading

from libreevolve.core.async_coordinator import (
    STATUS_EVALUATED,
    STATUS_FAILED,
    BoundedEvaluationCoordinator,
    EvaluationJob,
    EvaluationReceipt,
)
from libreevolve.core.candidate import CandidateWorkspace
from libreevolve.core.evaluator import EvaluationResult


def test_malformed_receipts_leave_running_ticket_and_ordered_drain_intact():
    started = threading.Event()
    release = threading.Event()
    admitted = []
    result = EvaluationResult(fitness=0.5, metrics={}, is_valid=True)

    def evaluate(workspace, diff_error):
        if workspace.code == "first":
            started.set()
            assert release.wait(5)
        return result

    def admit(completed):
        admitted.append(completed.sequence)
        return {}

    coord = BoundedEvaluationCoordinator(evaluate, worker_count=1, queue_capacity=2, admit=admit)
    try:
        first = coord.submit(EvaluationJob("first", CandidateWorkspace.from_code("first")))
        assert started.wait(5)
        second = coord.submit(EvaluationJob("second", CandidateWorkspace.from_code("second")))
        receipt = EvaluationReceipt(
            first.sequence,
            first.candidate_id,
            first.workspace_sha256,
            first.attempt_token,
            STATUS_EVALUATED,
            "worker",
            result,
        )
        bad_fields = [
            {"status": []},
            {"status": {}},
            {"status": None},
            {"status": "unknown"},
            {"sequence": True},
            {"sequence": []},
            {"sequence": "0"},
            {"worker_id": ""},
            {"worker_id": []},
            {"worker_id": None},
            {"result": None},
            {"result": {}},
            {"status": STATUS_FAILED, "result": result},
        ]
        for changes in bad_fields:
            decision = coord.deliver(replace(receipt, **changes))
            assert not decision.accepted and decision.reason == "invalid_receipt"
        queued = replace(
            receipt,
            sequence=second.sequence,
            candidate_id=second.candidate_id,
            workspace_sha256=second.workspace_sha256,
            attempt_token=second.attempt_token,
        )
        assert coord.deliver(queued).reason == "not_started"
        assert coord.collect() == []
        snapshot = coord.snapshot()
        assert snapshot["completion_order"] == []
        assert snapshot["admission_order"] == []
        assert snapshot["status_counts"][STATUS_EVALUATED] == 0
        assert [r["reason"] for r in snapshot["rejected_receipts"]] == (
            ["invalid_receipt"] * len(bad_fields) + ["not_started"]
        )
        release.set()
        coord.close()
        completed = coord.collect()
        assert [item.sequence for item in completed] == [first.sequence, second.sequence]
        assert all(item.status == STATUS_EVALUATED and item.result is result for item in completed)
        assert admitted == [first.sequence, second.sequence]
        snapshot = coord.snapshot()
        assert snapshot["completion_order"] == [first.sequence, second.sequence]
        assert snapshot["admission_order"] == [first.sequence, second.sequence]
        assert snapshot["pending_admission_count"] == 0
        assert snapshot["closed"] and snapshot["running_count"] == 0
        assert len(snapshot["rejected_receipts"]) == len(bad_fields) + 1
    finally:
        release.set()
        coord.close(cancel_pending=True)
