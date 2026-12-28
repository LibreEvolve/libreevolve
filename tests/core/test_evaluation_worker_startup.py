"""Lifecycle regressions for concurrent worker startup and shutdown."""

import threading

import pytest

from libreevolve.core.async_coordinator import (
    BoundedEvaluationCoordinator,
    CoordinatorClosed,
    EvaluationJob,
)
from libreevolve.core.candidate import CandidateWorkspace
from libreevolve.core.evaluator import EvaluationResult

WAIT = 5.0


def job(name):
    return EvaluationJob(candidate_id=name, workspace=CandidateWorkspace.from_code("x = 1\n"))


def coordinator():
    return BoundedEvaluationCoordinator(
        lambda ws, diff: EvaluationResult(fitness=1.0, metrics={}, is_valid=True),
        worker_count=2,
        queue_capacity=2,
    )


def run_in_thread(fn):
    errors = []
    done = threading.Event()

    def run():
        try:
            fn()
        except BaseException as exc:
            errors.append(exc)
        finally:
            done.set()

    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    return thread, done, errors


def test_close_waits_for_startup_and_never_joins_an_unstarted_worker(monkeypatch):
    coord = coordinator()
    paused = threading.Event()
    release = threading.Event()
    original = threading.Thread.start

    def start(thread):
        if thread.name == "libreevolve-eval-worker-000":
            paused.set()
            assert release.wait(WAIT)
        original(thread)

    monkeypatch.setattr(threading.Thread, "start", start)
    starter, started, start_errors = run_in_thread(coord.start)
    try:
        assert paused.wait(WAIT)
        closer, closed, close_errors = run_in_thread(coord.close)
        assert not closed.wait(0.1)
    finally:
        release.set()
    assert started.wait(WAIT)
    assert closed.wait(WAIT)
    starter.join(WAIT)
    closer.join(WAIT)
    assert not start_errors and not close_errors
    assert coord.close()["closed"]
    assert all(not worker.is_alive() for worker in coord._threads)
    with pytest.raises(CoordinatorClosed):
        coord.submit(job("late"))
    assert coord.snapshot()["submitted_count"] == 0


def test_failed_second_worker_cleans_up_and_rejects_concurrent_submission(monkeypatch):
    coord = coordinator()
    paused = threading.Event()
    release = threading.Event()
    original = threading.Thread.start
    failure = RuntimeError("second worker failed")
    workers = []

    def start(thread):
        if thread.name.startswith("libreevolve-eval-worker-"):
            workers.append(thread)
            if thread.name.endswith("001"):
                paused.set()
                assert release.wait(WAIT)
                raise failure
        original(thread)

    monkeypatch.setattr(threading.Thread, "start", start)
    starter, started, start_errors = run_in_thread(lambda: coord.submit(job("first")))
    try:
        assert paused.wait(WAIT)
        submitter, submitted, submit_errors = run_in_thread(lambda: coord.submit(job("second")))
        assert not submitted.wait(0.1)
    finally:
        release.set()
    assert started.wait(WAIT)
    assert submitted.wait(WAIT)
    starter.join(WAIT)
    submitter.join(WAIT)
    assert start_errors == [failure]
    assert len(submit_errors) == 1 and isinstance(submit_errors[0], CoordinatorClosed)
    assert all(not worker.is_alive() for worker in workers)
    snapshot = coord.close()
    assert snapshot["closed"] and snapshot["submitted_count"] == 0
    assert snapshot["pending_admission_count"] == 0
    assert coord.collect() == []
    assert coord.close()["closed"]
    with pytest.raises(CoordinatorClosed):
        coord.submit(job("later"))
