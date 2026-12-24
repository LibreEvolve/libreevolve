"""Offline unit tests for the async evaluation window (issue #252).

Workers are synchronized with events only: no sleeps, no model requests.
"""

from __future__ import annotations

import threading

import pytest

from libreevolve.core.candidate import CandidateWorkspace
from libreevolve.core.evaluation_window import (
    ASYNC_EVALUATION_WINDOW_SCHEMA,
    ITEM_DEFERRED,
    ITEM_RESOLVED,
    ITEM_SUBMITTED,
    AsyncEvaluationWindow,
    AsyncEvaluationWindowError,
    validate_async_evaluation_window_snapshot,
    workspace_dedupe_keys,
)
from libreevolve.core.evaluator import EvaluationResult

WAIT = 60.0


def _workspace(code: str) -> CandidateWorkspace:
    return CandidateWorkspace.from_code(code)


def _result(score: float) -> EvaluationResult:
    return EvaluationResult(fitness=score, metrics={"score": score}, is_valid=True)


def _scores(window: AsyncEvaluationWindow) -> list[tuple[str, str, float | None]]:
    released = []
    for item in window.drain():
        released.append(
            (item.candidate_id, item.kind, None if item.result is None else item.result.fitness)
        )
    return released


def test_drain_releases_in_submission_order_when_workers_finish_out_of_order():
    second_finished = threading.Event()

    def evaluate(workspace, diff_error):
        if "first" in workspace.code:
            assert second_finished.wait(WAIT), "second evaluation never finished"
            return _result(0.1)
        return _result(0.2)

    def evaluate_and_signal(workspace, diff_error):
        result = evaluate(workspace, diff_error)
        if "second" in workspace.code:
            second_finished.set()
        return result

    window = AsyncEvaluationWindow(evaluate_and_signal, worker_count=2, queue_capacity=2)
    window.submit("candidate-a", "a", _workspace("first = 1\n"), None)
    window.submit("candidate-b", "b", _workspace("second = 1\n"), None)

    assert _scores(window) == [
        ("candidate-a", ITEM_SUBMITTED, 0.1),
        ("candidate-b", ITEM_SUBMITTED, 0.2),
    ]
    window.close()
    snapshot = window.snapshot()
    assert snapshot["schema"] == ASYNC_EVALUATION_WINDOW_SCHEMA
    assert snapshot["coordinator"]["completion_order"] == [1, 0]
    assert snapshot["coordinator"]["admission_order"] == [0, 1]
    assert validate_async_evaluation_window_snapshot(snapshot) == {"ok": True, "issues": []}


def test_resolved_and_deferred_items_keep_their_place_in_order():
    gate = threading.Event()

    def evaluate(workspace, diff_error):
        assert gate.wait(WAIT)
        return _result(0.5)

    window = AsyncEvaluationWindow(evaluate, worker_count=1, queue_capacity=2)
    window.add_resolved("candidate-a", "a", _result(0.9))
    window.submit("candidate-b", "b", _workspace("b = 1\n"), None)
    window.add_deferred("candidate-c", "c")
    assert window.pending_count == 3
    assert window.pending_evaluation_count == 2
    gate.set()

    assert _scores(window) == [
        ("candidate-a", ITEM_RESOLVED, 0.9),
        ("candidate-b", ITEM_SUBMITTED, 0.5),
        ("candidate-c", ITEM_DEFERRED, None),
    ]
    window.close()
    assert window.snapshot()["item_counts"] == {
        ITEM_DEFERRED: 1,
        ITEM_RESOLVED: 1,
        ITEM_SUBMITTED: 1,
    }


def test_in_flight_keys_cover_only_submitted_items():
    gate = threading.Event()
    window = AsyncEvaluationWindow(
        lambda workspace, diff_error: gate.wait(WAIT) and _result(0.3),
        worker_count=1,
        queue_capacity=1,
    )
    keys = workspace_dedupe_keys(_workspace("x = 1\n"), ast_identity=("canon", "abc"))
    assert any(key.startswith("ast:canon:") for key in keys)
    window.add_resolved("candidate-a", "a", _result(0.1))
    assert window.in_flight_keys() == frozenset()
    window.submit("candidate-b", "b", _workspace("x = 1\n"), None, dedupe_keys=keys)
    assert window.in_flight_keys() == keys
    gate.set()
    list(window.drain())
    assert window.in_flight_keys() == frozenset()
    window.close()


def test_worker_exception_is_reraised_unchanged_in_order():
    failure = ValueError("fictional evaluator failure")

    def evaluate(workspace, diff_error):
        if "bad" in workspace.code:
            raise failure
        return _result(0.4)

    window = AsyncEvaluationWindow(evaluate, worker_count=2, queue_capacity=2)
    window.submit("candidate-a", "a", _workspace("good = 1\n"), None)
    window.submit("candidate-b", "b", _workspace("bad = 1\n"), None)
    drained = window.drain()
    assert next(drained).candidate_id == "candidate-a"
    with pytest.raises(ValueError) as raised:
        next(drained)
    assert raised.value is failure
    window.close()


def test_diff_error_jobs_with_identical_workspaces_keep_their_own_failures():
    calls: list[object] = []

    def evaluate(workspace, diff_error):
        calls.append(diff_error)
        return _result(0.0)

    window = AsyncEvaluationWindow(evaluate, worker_count=2, queue_capacity=2)
    parent = _workspace("parent = 1\n")
    window.submit("candidate-a", "a", parent, "search_miss")
    window.submit("candidate-b", "b", parent, "other_error")
    assert [item.candidate_id for item in window.drain()] == ["candidate-a", "candidate-b"]
    window.close()
    assert sorted(calls) == ["other_error", "search_miss"]


def test_duplicate_candidate_ids_and_closed_window_are_rejected():
    window = AsyncEvaluationWindow(
        lambda workspace, diff_error: _result(0.0), worker_count=1, queue_capacity=1
    )
    window.add_resolved("candidate-a", "a", _result(0.0))
    with pytest.raises(AsyncEvaluationWindowError, match="already added"):
        window.add_deferred("candidate-a", "a")
    list(window.drain())
    window.close()
    with pytest.raises(AsyncEvaluationWindowError, match="closed"):
        window.add_deferred("candidate-b", "b")


def test_snapshot_validator_reports_undrained_work():
    gate = threading.Event()
    window = AsyncEvaluationWindow(
        lambda workspace, diff_error: gate.wait(WAIT) and _result(0.0),
        worker_count=1,
        queue_capacity=1,
    )
    window.submit("candidate-a", "a", _workspace("a = 1\n"), None)
    report = validate_async_evaluation_window_snapshot(window.snapshot())
    assert report["ok"] is False
    assert "pending_items_not_drained" in report["issues"]
    gate.set()
    list(window.drain())
    window.close()
    assert validate_async_evaluation_window_snapshot(window.snapshot())["ok"] is True
    assert validate_async_evaluation_window_snapshot("nope")["ok"] is False
