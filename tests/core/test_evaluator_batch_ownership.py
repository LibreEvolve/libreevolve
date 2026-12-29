"""Batch ownership of the async evaluator's admission stream."""

import asyncio
import threading

import pytest

from libreevolve.core.async_coordinator import EvaluationJob, QueueFull
from libreevolve.core.async_evaluator import AsyncCandidateEvaluationController
from libreevolve.core.candidate import CandidateWorkspace
from libreevolve.core.evaluator import EvaluationResult

WAIT = 5


def job(number):
    return EvaluationJob(candidate_id=str(number), workspace=CandidateWorkspace.from_code(f'x = {number}\n'))


class Gate:
    def __init__(self):
        self.started = threading.Event()
        self.release = threading.Event()

    def evaluate(self, workspace, diff_error):
        self.started.set()
        assert self.release.wait(WAIT)
        return EvaluationResult(fitness=1.0, metrics={}, is_valid=True)


def test_pending_manual_result_is_not_collected_by_batch():
    async def run():
        gate = Gate()
        async with AsyncCandidateEvaluationController(gate.evaluate, worker_count=1, queue_capacity=1, max_backlog=1) as controller:
            await controller.submit(job(0))
            try:
                with pytest.raises(RuntimeError, match='batch'):
                    await asyncio.wait_for(controller.evaluate_all([job(1)]), WAIT)
            finally:
                gate.release.set()
            assert [o.candidate_id for o in await controller.collect(wait=True)] == ['0']
            assert await controller.collect() == []
            assert [o.candidate_id for o in await controller.evaluate_all([job(1), job(2)])] == ['1', '2']
    asyncio.run(run())


def test_overlapping_batch_submit_and_collect_are_refused():
    async def run():
        gate = Gate()
        admitted = []
        async with AsyncCandidateEvaluationController(gate.evaluate, worker_count=1, queue_capacity=1, max_backlog=1, admit=lambda c: admitted.append(c.candidate_id) or {}) as controller:
            batch = asyncio.create_task(controller.evaluate_all([job(0), job(1)]))
            try:
                assert await asyncio.to_thread(gate.started.wait, WAIT)
                with pytest.raises(RuntimeError, match='batch'):
                    await controller.evaluate_all([job(2)])
                with pytest.raises(RuntimeError, match='batch'):
                    await controller.submit(job(3))
                with pytest.raises(RuntimeError, match='batch'):
                    await controller.collect()
            finally:
                gate.release.set()
            assert [o.candidate_id for o in await asyncio.wait_for(batch, WAIT)] == ['0', '1']
            assert admitted == ['0', '1']
            assert await controller.collect() == []
    asyncio.run(run())


def test_reserved_submission_blocks_batch(monkeypatch):
    async def run():
        gate = Gate()
        gate.release.set()
        async with AsyncCandidateEvaluationController(gate.evaluate, worker_count=1, queue_capacity=1, max_backlog=1) as controller:
            original = controller._coordinator.submit
            def full(*args, **kwargs):
                raise QueueFull('controlled queue')
            monkeypatch.setattr(controller._coordinator, 'submit', full)
            pending = asyncio.create_task(controller.submit(job(0)))
            await asyncio.sleep(0)
            assert controller._reserved == 1
            with pytest.raises(RuntimeError, match='batch'):
                await controller.evaluate_all([job(1)])
            monkeypatch.setattr(controller._coordinator, 'submit', original)
            controller._wake_submitters()
            await asyncio.wait_for(pending, WAIT)
            assert [o.candidate_id for o in await controller.collect(wait=True)] == ['0']
            assert [o.candidate_id for o in await controller.evaluate_all([job(1)])] == ['1']
    asyncio.run(run())


def test_failure_and_cancellation_release_batch_ownership():
    async def run():
        gate = Gate()
        async with AsyncCandidateEvaluationController(gate.evaluate, worker_count=1, queue_capacity=1, max_backlog=1) as controller:
            # Invalid second submission fails while the first is still running.
            with pytest.raises(ValueError):
                await asyncio.wait_for(controller.evaluate_all([job(0), None]), WAIT)
            with pytest.raises(RuntimeError, match='batch'):
                await controller.evaluate_all([job(1)])
            gate.release.set()
            assert [o.candidate_id for o in await controller.collect(wait=True)] == ['0']
            gate.release.clear()
            gate.started.clear()
            batch = asyncio.create_task(controller.evaluate_all([job(2), job(3)]))
            assert await asyncio.to_thread(gate.started.wait, WAIT)
            batch.cancel()
            with pytest.raises(asyncio.CancelledError):
                await batch
            gate.release.set()
            assert [o.candidate_id for o in await controller.collect(wait=True)] == ['2']
            assert await controller.collect() == []
            assert [o.candidate_id for o in await controller.evaluate_all([job(4), job(5)])] == ['4', '5']
    asyncio.run(run())


def test_cancelled_batch_preserves_already_collected_prefix():
    async def run():
        gate = Gate()
        def evaluate(workspace, diff_error):
            if workspace.code == 'x = 1\n':
                return gate.evaluate(workspace, diff_error)
            return EvaluationResult(fitness=1.0, metrics={}, is_valid=True)
        async with AsyncCandidateEvaluationController(evaluate, worker_count=1, queue_capacity=1, max_backlog=1) as controller:
            batch = asyncio.create_task(controller.evaluate_all([job(0), job(1)]))
            assert await asyncio.to_thread(gate.started.wait, WAIT)
            batch.cancel()
            with pytest.raises(asyncio.CancelledError):
                await batch
            assert [o.candidate_id for o in await controller.collect()] == ['0']
            with pytest.raises(RuntimeError, match='batch'):
                await controller.evaluate_all([job(2)])
            gate.release.set()
            assert [o.candidate_id for o in await controller.collect(wait=True)] == ['1']
            assert await controller.collect() == []
            assert [o.candidate_id for o in await controller.evaluate_all([job(2)])] == ['2']
    asyncio.run(run())


def test_inflight_manual_collect_blocks_batch():
    async def run():
        gate = Gate()
        async with AsyncCandidateEvaluationController(gate.evaluate, worker_count=1, queue_capacity=1, max_backlog=1) as controller:
            await controller.submit(job(0))
            collecting = asyncio.create_task(controller.collect(wait=True))
            try:
                while not controller._collecting:
                    await asyncio.sleep(0)
                with pytest.raises(RuntimeError, match='batch'):
                    await controller.evaluate_all([job(1)])
            finally:
                gate.release.set()
            assert [o.candidate_id for o in await collecting] == ['0']
            assert await controller.collect() == []
    asyncio.run(run())
