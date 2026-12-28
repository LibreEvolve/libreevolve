"""Cancellation at the queue and ticket registration boundaries."""

import asyncio
import threading

import pytest

from libreevolve.core.async_coordinator import EvaluationJob, QueueFull
from libreevolve.core.async_evaluator import (
    BACKPRESSURE_REFUSE,
    AsyncCandidateEvaluationController,
)
from libreevolve.core.candidate import CandidateWorkspace
from libreevolve.core.evaluator import EvaluationResult

WAIT = 5


def job(name):
    return EvaluationJob(name, CandidateWorkspace.from_code(name))


def test_cancel_full_queue_and_wake_remaining_submitter():
    async def scenario():
        started = threading.Event()
        release = threading.Event()
        seen = []
        admitted = []

        def evaluate(workspace, _):
            seen.append(workspace.code)
            if workspace.code == "first":
                started.set()
                assert release.wait(WAIT)
            return EvaluationResult(fitness=1, metrics={}, is_valid=True)

        controller = AsyncCandidateEvaluationController(
            evaluate, worker_count=1, queue_capacity=1, max_backlog=5,
            admit=lambda completed: admitted.append(completed.candidate_id),
        )
        try:
            async with controller:
                await controller.submit(job("first"))
                assert await asyncio.to_thread(started.wait, WAIT)
                await controller.submit(job("second"))
                abandoned = asyncio.create_task(controller.submit(job("abandoned")))
                survivor = asyncio.create_task(controller.submit(job("survivor")))
                await asyncio.sleep(0)
                assert not abandoned.done() and not survivor.done()
                with pytest.raises(QueueFull):
                    await controller.submit(job("refused"), backpressure=BACKPRESSURE_REFUSE)
                abandoned.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await abandoned
                assert controller._reserved == 1
                release.set()
                ticket = await asyncio.wait_for(survivor, WAIT)
                assert ticket.sequence == 2
                outcomes = []
                while len(outcomes) < 3:
                    outcomes.extend(await asyncio.wait_for(controller.collect(wait=True), WAIT))
                assert await controller.collect() == []
            assert [o.candidate_id for o in outcomes] == ["first", "second", "survivor"]
            assert [o.sequence for o in outcomes] == [0, 1, 2]
            assert [o.job.candidate_id for o in outcomes] == admitted == seen
            assert controller._reserved == 0
            assert not controller._jobs and not controller._job_by_candidate
            assert not controller._workspaces and not controller._candidate_by_workspace
            assert controller.snapshot()["validation"]["ok"]
        finally:
            release.set()

    asyncio.run(scenario())


def test_cancellation_requested_during_ticket_registration_keeps_ticket_tracked():
    async def scenario():
        def evaluate(workspace, _):
            return EvaluationResult(fitness=1, metrics={}, is_valid=True)

        controller = AsyncCandidateEvaluationController(evaluate, worker_count=1, queue_capacity=1)
        async with controller:
            original = controller._coordinator.submit
            task = None

            def cancel_after_acceptance(*args, **kwargs):
                ticket = original(*args, **kwargs)
                task.cancel()
                return ticket

            controller._coordinator.submit = cancel_after_acceptance

            async def submitter():
                await controller.submit(job("accepted"))
                await asyncio.sleep(0)

            task = asyncio.create_task(submitter())
            with pytest.raises(asyncio.CancelledError):
                await task
            assert controller._reserved == 0
            outcomes = await asyncio.wait_for(controller.collect(wait=True), WAIT)
            assert [(o.sequence, o.candidate_id) for o in outcomes] == [(0, "accepted")]
            assert await controller.collect() == []
        assert controller.snapshot()["validation"]["ok"]

    asyncio.run(scenario())


def test_cancelling_queued_ticket_wakes_waiter_and_preserves_order():
    async def scenario():
        started = threading.Event()
        release = threading.Event()
        seen = []

        def evaluate(workspace, _):
            seen.append(workspace.code)
            if workspace.code == "first":
                started.set()
                assert release.wait(WAIT)
            return EvaluationResult(fitness=1, metrics={}, is_valid=True)

        controller = AsyncCandidateEvaluationController(
            evaluate, worker_count=1, queue_capacity=1, max_backlog=4
        )
        try:
            async with controller:
                await controller.submit(job("first"))
                assert await asyncio.to_thread(started.wait, WAIT)
                queued = await controller.submit(job("cancelled"))
                waiting = asyncio.create_task(controller.submit(job("next")))
                await asyncio.sleep(0)
                assert not waiting.done()
                assert controller.cancel(queued.sequence)
                assert (await asyncio.wait_for(waiting, WAIT)).sequence == 2
                release.set()
                outcomes = []
                while len(outcomes) < 3:
                    outcomes.extend(await asyncio.wait_for(controller.collect(wait=True), WAIT))
            assert [o.candidate_id for o in outcomes] == ["first", "cancelled", "next"]
            assert outcomes[1].status == "cancelled"
            assert seen == ["first", "next"]
            assert controller._reserved == 0
            assert controller.snapshot()["validation"]["ok"]
        finally:
            release.set()

    asyncio.run(scenario())


def test_submission_failure_releases_reservation_and_identity():
    async def scenario():
        controller = AsyncCandidateEvaluationController(
            lambda ws, error: EvaluationResult(fitness=1, metrics={}, is_valid=True),
            worker_count=1, queue_capacity=1,
        )
        async with controller:
            original = controller._coordinator.submit

            def fail(*args, **kwargs):
                raise RuntimeError("submission failed")

            controller._coordinator.submit = fail
            with pytest.raises(RuntimeError, match="submission failed"):
                await controller.submit(job("retry"))
            assert controller._reserved == 0
            assert not controller._job_by_candidate and not controller._workspaces
            assert not controller._candidate_by_workspace
            controller._coordinator.submit = original
            assert (await controller.submit(job("retry"))).sequence == 0
            assert [o.candidate_id for o in await controller.collect(wait=True)] == ["retry"]
        assert controller.snapshot()["validation"]["ok"]

    asyncio.run(scenario())


def test_closing_wakes_queue_waiter_without_accepting_it():
    async def scenario():
        started = threading.Event()
        release = threading.Event()
        seen = []

        def evaluate(workspace, _):
            seen.append(workspace.code)
            if workspace.code == "first":
                started.set()
                assert release.wait(WAIT)
            return EvaluationResult(fitness=1, metrics={}, is_valid=True)

        controller = AsyncCandidateEvaluationController(
            evaluate, worker_count=1, queue_capacity=1, max_backlog=3
        )
        await controller.submit(job("first"))
        assert await asyncio.to_thread(started.wait, WAIT)
        await controller.submit(job("second"))
        waiting = asyncio.create_task(controller.submit(job("waiting")))
        await asyncio.sleep(0)
        closing = asyncio.create_task(controller.aclose())
        try:
            with pytest.raises(RuntimeError, match="closed"):
                await asyncio.wait_for(waiting, WAIT)
            assert controller._reserved == 0
        finally:
            release.set()
        await asyncio.wait_for(closing, WAIT)
        outcomes = await controller.collect()
        assert [o.candidate_id for o in outcomes] == ["first", "second"]
        assert seen == ["first", "second"]
        assert controller.snapshot()["validation"]["ok"]

    asyncio.run(scenario())
