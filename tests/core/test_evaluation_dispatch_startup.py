"""Lifecycle regressions for the synchronous evaluation dispatcher."""

import asyncio
import concurrent.futures
import threading
import time

import pytest

from libreevolve.core.async_coordinator import STATUS_EVALUATED, EvaluationJob
from libreevolve.core.async_evaluation_dispatch import (
    ControllerEvaluationDispatcher,
    validate_dispatch_ledger,
)
from libreevolve.core.candidate import CandidateWorkspace
from libreevolve.core.evaluator import EvaluationResult

_LOOP_THREAD = "libreevolve-async-evaluation-dispatch"
_FIRST_WORKER = "libreevolve-eval-worker-000"
_SECOND_WORKER = "libreevolve-eval-worker-001"
_WAIT = 5.0


def _evaluate(workspace, diff_error):
    return EvaluationResult(fitness=1.0, metrics={}, is_valid=True)


def _job():
    return EvaluationJob("candidate", CandidateWorkspace.from_code("x = 1\n"))


@pytest.mark.parametrize(
    ("failed_thread", "expected_threads"),
    [
        pytest.param(_LOOP_THREAD, [_LOOP_THREAD], id="private-thread"),
        pytest.param(
            _SECOND_WORKER,
            [_LOOP_THREAD, _FIRST_WORKER, _SECOND_WORKER],
            id="second-evaluator-worker",
        ),
    ],
)
def test_dispatcher_start_failure_cleans_up(monkeypatch, failed_thread, expected_threads):
    dispatcher = ControllerEvaluationDispatcher(_evaluate, worker_count=2, queue_capacity=2)
    initial_ledger = dispatcher.ledger()
    failure = RuntimeError(f"could not start {failed_thread}")
    threads = {}
    loops = []
    original_start = threading.Thread.start
    original_new_event_loop = asyncio.new_event_loop

    def new_event_loop():
        loop = original_new_event_loop()
        loops.append(loop)
        return loop

    def start(thread):
        if thread.name in (_LOOP_THREAD, _FIRST_WORKER, _SECOND_WORKER):
            threads[thread.name] = thread
        if thread.name == failed_thread:
            if failed_thread == _SECOND_WORKER:
                assert threads[_FIRST_WORKER].is_alive()
            raise failure
        original_start(thread)

    monkeypatch.setattr(asyncio, "new_event_loop", new_event_loop)
    monkeypatch.setattr(threading.Thread, "start", start)
    try:
        with pytest.raises(RuntimeError) as exc_info:
            dispatcher.submit(_job())
        assert exc_info.value is failure
        assert list(threads) == expected_threads
        assert all(not thread.is_alive() for thread in threads.values())
        assert len(loops) == 1
        assert loops[0].is_closed()
        assert dispatcher.outstanding_count == 0
        assert dispatcher.ledger() == initial_ledger
        assert dispatcher.ledger()["dispatched"] == 0
        assert dispatcher.collect() == []

        snapshot = dispatcher.close()
        assert snapshot["submitted_count"] == 0
        assert dispatcher.close() == snapshot
    finally:
        dispatcher.close()
        # Dispose of resources left behind if the cleanup assertions regress.
        loop_thread = threads.get(_LOOP_THREAD)
        for loop in loops:
            if loop.is_running():
                loop.call_soon_threadsafe(loop.stop)
                assert loop_thread is not None
                loop_thread.join(_WAIT)
            if not loop.is_running() and not loop.is_closed():
                loop.close()


def test_dispatcher_normal_lifecycle_accounts_for_collected_work():
    dispatcher = ControllerEvaluationDispatcher(_evaluate, worker_count=2, queue_capacity=2)
    job = _job()
    try:
        ticket = dispatcher.submit(job)
        assert dispatcher.outstanding_count == 1
        completed = dispatcher.collect(wait=True, timeout=_WAIT)
        assert [(item.sequence, item.candidate_id, item.status) for item in completed] == [
            (ticket.sequence, job.candidate_id, STATUS_EVALUATED),
        ]
        assert dispatcher.outstanding_count == 0
    finally:
        snapshot = dispatcher.close()

    assert snapshot["closed"]
    assert snapshot["submitted_count"] == 1
    ledger = dispatcher.ledger()
    assert ledger["dispatched"] == ledger["accounted"] == ledger["charged_evaluations"] == 1
    assert ledger["started"] == 1
    assert ledger["dispositions"]["released:evaluated"] == 1
    assert validate_dispatch_ledger(ledger)["ok"]


def test_interrupted_thread_start_before_identifier_is_published(monkeypatch):
    dispatcher = ControllerEvaluationDispatcher(_evaluate, worker_count=2, queue_capacity=2)
    initial_ledger = dispatcher.ledger()
    ident_blocked = threading.Event()
    release_ident = threading.Event()
    failure = KeyboardInterrupt("interrupted during thread launch")
    original_set_ident = threading.Thread._set_ident
    original_start = threading.Thread.start

    def set_ident(thread):
        if thread.name == _LOOP_THREAD:
            ident_blocked.set()
            release_ident.wait(_WAIT)
        original_set_ident(thread)

    def start(thread):
        if thread.name != _LOOP_THREAD:
            return original_start(thread)

        def interrupt_wait(timeout=None):
            assert ident_blocked.wait(_WAIT)
            assert thread.ident is None
            raise failure

        # Thread.start waits here after launching the native thread. Restore
        # the real wait before dispatcher cleanup uses the same event.
        with monkeypatch.context() as patch:
            patch.setattr(thread._started, "wait", interrupt_wait)
            original_start(thread)

    def release_after_cleanup_begins():
        assert ident_blocked.wait(_WAIT)
        deadline = time.monotonic() + _WAIT
        while not dispatcher._loop.is_closed() and time.monotonic() < deadline:
            time.sleep(0.001)
        # Give the interrupted caller time to return if it fails to wait.
        time.sleep(0.1)
        release_ident.set()

    helper = threading.Thread(target=release_after_cleanup_begins)
    helper.start()
    monkeypatch.setattr(threading.Thread, "_set_ident", set_ident)
    monkeypatch.setattr(threading.Thread, "start", start)
    try:
        with pytest.raises(KeyboardInterrupt) as exc_info:
            dispatcher.submit(_job())
        assert exc_info.value is failure
        assert dispatcher._thread._started.is_set()
        assert not dispatcher._thread.is_alive()
        assert dispatcher._loop.is_closed()
        assert dispatcher.ledger() == initial_ledger
        assert dispatcher.outstanding_count == 0
        assert dispatcher.close() == dispatcher.close()
    finally:
        release_ident.set()
        helper.join(_WAIT)
        if dispatcher._thread._started.wait(_WAIT):
            dispatcher._thread.join(_WAIT)
        if not dispatcher._loop.is_closed():
            if dispatcher._loop.is_running():
                dispatcher._loop.call_soon_threadsafe(dispatcher._loop.stop)
            else:
                dispatcher._loop.close()


@pytest.mark.parametrize("thread_limit", [False, True], ids=["normal", "no-spare-thread"])
def test_interrupted_entry_closes_started_workers(monkeypatch, thread_limit):
    dispatcher = ControllerEvaluationDispatcher(_evaluate, worker_count=2, queue_capacity=2)
    initial_ledger = dispatcher.ledger()
    controller = dispatcher._controller
    original_enter = controller.__class__.__aenter__
    original_result = concurrent.futures.Future.result
    workers_started = threading.Event()
    entry_finished = threading.Event()
    failure = KeyboardInterrupt("interrupted while entering")
    interrupted = False

    def refuse_start(thread):
        raise RuntimeError("can't start new thread")

    async def delayed_enter(self):
        result = await original_enter(self)
        if thread_limit:
            # The evaluator workers consumed the last available threads.
            monkeypatch.setattr(threading.Thread, "start", refuse_start)
        workers_started.set()
        # Keep entry in progress after workers start, as an async entry may do.
        await asyncio.sleep(0.1)
        entry_finished.set()
        return result

    def interrupt_wait(future, timeout=None):
        nonlocal interrupted
        if threading.current_thread() is threading.main_thread() and not interrupted:
            assert workers_started.wait(_WAIT)
            interrupted = True
            raise failure
        return original_result(future, timeout=timeout)

    monkeypatch.setattr(controller.__class__, "__aenter__", delayed_enter)
    monkeypatch.setattr(concurrent.futures.Future, "result", interrupt_wait)
    try:
        with pytest.raises(KeyboardInterrupt) as exc_info:
            dispatcher.submit(_job())
        assert exc_info.value is failure
        assert entry_finished.is_set()
        assert all(not thread.is_alive() for thread in controller._coordinator._threads)
        assert len(controller._coordinator._threads) == 2
        assert not dispatcher._thread.is_alive()
        assert dispatcher._loop.is_closed()
        assert dispatcher.ledger() == initial_ledger
        assert dispatcher.outstanding_count == 0
        assert dispatcher.collect() == []
        snapshot = dispatcher.close()
        assert snapshot["closed"]
        assert snapshot["submitted_count"] == 0
        assert dispatcher.close() == snapshot
    finally:
        # Also release workers when run against the unfixed implementation.
        controller._coordinator.close(cancel_pending=True)
        dispatcher.close()
