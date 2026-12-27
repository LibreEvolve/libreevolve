"""Offline process adapter tests using spawn-safe fixtures."""
import os
import time

import pytest

from libreevolve.core.async_coordinator import EvaluationJob, QueueFull
from libreevolve.core.candidate import CandidateWorkspace
from libreevolve.core.evaluation_window import AsyncEvaluationWindow
from libreevolve.core.evaluator import EvaluationResult
from libreevolve.core.leased_dispatch import LeasedEvaluationCoordinator


def evaluate(workspace, diff_error):
    mode = workspace.code
    if mode == 'crash' or (mode == 'retry' and not os.path.exists(diff_error)):
        if mode == 'retry':
            open(diff_error, 'w').close()
        os._exit(7)
    if mode == 'slow':
        time.sleep(0.5)
    return EvaluationResult(fitness=1.0, metrics={}, is_valid=True)


def job(name, mode='ok', diff=None):
    return EvaluationJob(name, CandidateWorkspace(files={'main.py': mode}), diff)


def coordinator(**kwargs):
    return LeasedEvaluationCoordinator(lambda *_: None, process_evaluate=evaluate,
        worker_count=kwargs.pop('worker_count', 2), queue_capacity=2,
        max_dispatches=kwargs.pop('max_dispatches', 5), ttl_seconds=1,
        heartbeat_interval_seconds=0.1, **kwargs)


def test_window_releases_in_order_and_keeps_callbacks_in_parent():
    created = []
    def factory(callback, **kwargs):
        c = LeasedEvaluationCoordinator(callback, process_evaluate=evaluate,
            max_dispatches=3, ttl_seconds=1, heartbeat_interval_seconds=0.1, **kwargs)
        created.append(c)
        return c
    window = AsyncEvaluationWindow(lambda *_: None, worker_count=2, queue_capacity=2,
                                   coordinator_factory=factory)
    try:
        window.submit('a', None, job('a', 'slow').workspace, None)
        window.submit('b', None, job('b').workspace, None)
        assert [x.candidate_id for x in window.drain()] == ['a', 'b']
        assert created[0].snapshot()['completion_order'] == [1, 0]
    finally:
        window.close()
    assert not created[0].worker_pids()


def test_retry_and_incremental_uncertain_charges(tmp_path):
    c = coordinator(worker_count=1, max_dispatches=2)
    try:
        ticket = c.submit(job('a', 'retry', str(tmp_path / 'gate')))
        completed = c.collect(wait=True, timeout=20)
        assert len(completed) == 1 and completed[0].sequence == ticket.sequence
        assert completed[0].candidate_id == ticket.candidate_id
        assert completed[0].status == 'evaluated'
        assert c.take_uncertain_charges() == 1
        assert c.take_uncertain_charges() == 0
        assert c.pool_report()['physical_dispatches'] == 2
    finally:
        c.close(cancel_pending=True)


def test_exhaustion_and_cancel_cleanup():
    c = coordinator(worker_count=1, max_dispatches=1)
    try:
        c.submit(job('a', 'crash'))
        c.submit(job('b'))
        completed = c.collect(wait=True, timeout=20)
        completed += c.collect(wait=True, timeout=20)
        assert [x.status for x in completed] == ['failed', 'failed']
        assert c.pool_report()['physical_dispatches'] == 1
    finally:
        c.close(cancel_pending=True)
    assert not c.worker_pids()


def test_bounds_cancel_and_rejected_jobs_have_no_side_effects():
    c = coordinator(worker_count=1, max_dispatches=3)
    try:
        first = c.submit(job('a', 'slow'))
        second = c.submit(job('b'))
        third = c.submit(job('c'))
        with pytest.raises(QueueFull):
            c.submit(job('d'), block=False)
        assert c.cancel(third.sequence)
        assert not c.cancel(third.sequence)
        rows = []
        while len(rows) < 3:
            rows.extend(c.collect(wait=True, timeout=20))
        assert [x.sequence for x in rows] == [first.sequence, second.sequence, third.sequence]
        assert rows[-1].status == 'cancelled'
        assert c.pool_report()['physical_dispatches'] == 2
    finally:
        c.close(cancel_pending=True)


def test_invalid_data_and_dead_worker_without_respawns():
    c = coordinator(worker_count=1, max_dispatches=3, max_respawns=0)
    try:
        with pytest.raises(ValueError, match='serializable'):
            c.submit(job('invalid', diff=lambda: None))
        assert c.pool_report()['work_items'] == 0
        ticket = c.submit(job('a', 'crash'))
        rows = c.collect(wait=True, timeout=30)
        assert len(rows) == 1 and rows[0].sequence == ticket.sequence
        assert rows[0].status == 'failed'
        assert rows[0].error_type == 'WorkerPoolExhausted'
        assert c.take_uncertain_charges() == 1
    finally:
        c.close(cancel_pending=True)
    assert not c.worker_pids()


def test_close_cancels_active_attempt_and_charges_it():
    c = coordinator(worker_count=1)
    c.submit(job('a', 'slow'))
    deadline = time.monotonic() + 30
    while not c.pool_report()['active_leases']:
        assert time.monotonic() < deadline
        c.collect(wait=False)
        time.sleep(0.01)
    c.close(cancel_pending=True, join_timeout=0)
    assert c.collect()[0].status == 'cancelled'
    assert c.take_uncertain_charges() == 1
    assert not c.worker_pids()
