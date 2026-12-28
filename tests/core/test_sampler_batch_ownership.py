"""Batch ownership and recovery, using local workers only."""

import asyncio
import threading

import pytest

from libreevolve.core.async_sampler import AsyncLLMSamplerController, SamplerRequest

WAIT = 5


class Worker:
    def __init__(self, gate=None):
        self.gate = gate
        self.started = threading.Event()
        self.call_history = []
        self.rewards = []

    def generate(self, prompt, role):
        self.started.set()
        if self.gate:
            assert self.gate.wait(WAIT)
        self.call_history.append({"id": prompt, "role": role})
        return prompt, 0

    def record_reward(self, index, reward, call_id):
        self.rewards.append((index, reward, call_id))
        return {"call_id": call_id}


def request(name):
    return SamplerRequest(name, name, role="mutation")


@pytest.mark.skipif(not hasattr(asyncio, "eager_task_factory"), reason="requires Python 3.12")
def test_batch_producer_registers_before_eager_submission():
    async def run():
        loop = asyncio.get_running_loop()
        previous_factory = loop.get_task_factory()
        async with AsyncLLMSamplerController([Worker()], queue_capacity=1) as sampler:
            loop.set_task_factory(asyncio.eager_task_factory)
            try:
                outcomes = await sampler.sample_all([request("a"), request("b")])
                assert [outcome.request_id for outcome in outcomes] == ["a", "b"]
                assert [outcome.request_id for outcome in await sampler.sample_all([request("c")])] == ["c"]
            finally:
                loop.set_task_factory(previous_factory)
    asyncio.run(asyncio.wait_for(run(), WAIT))


def test_uncollected_request_and_empty_batch_are_refused_without_side_effects():
    async def run():
        worker = Worker()
        async with AsyncLLMSamplerController([worker], queue_capacity=1, max_calls_by_role={"mutation": 3}) as sampler:
            old = await sampler.submit(request("old"))
            for batch in ([request("new")], []):
                with pytest.raises(RuntimeError, match="batch|outstanding"):
                    await sampler.sample_all(batch)
                assert sampler.remaining_role_call_capacity("mutation") == 2
            old_outcomes = await sampler.collect(wait=True)
            assert [o.request_id for o in old_outcomes] == [old.request_id]
            result = await sampler.sample_all([request("new")])
            assert [o.request_id for o in result] == ["new"]
            assert sampler.remaining_role_call_capacity("mutation") == 1
    asyncio.run(asyncio.wait_for(run(), WAIT))


def test_overlapping_batches_submissions_and_collectors_are_rejected_and_rewards_route():
    async def run():
        gate = threading.Event()
        first, second = Worker(gate), Worker()
        async with AsyncLLMSamplerController([first, second], queue_capacity=1, max_backlog=2, max_calls_by_role={"mutation": 5}) as sampler:
            batch = asyncio.create_task(sampler.sample_all([request("a"), request("b"), request("c")]))
            try:
                assert await asyncio.to_thread(first.started.wait, WAIT)
                with pytest.raises(RuntimeError, match="batch"):
                    await sampler.sample_all([])
                with pytest.raises(RuntimeError, match="batch"):
                    await sampler.submit(request("outside"))
                with pytest.raises(RuntimeError, match="batch"):
                    await sampler.collect()
                gate.set()
                outcomes = await batch
                assert [o.request_id for o in outcomes] == ["a", "b", "c"]
                assert sampler.remaining_role_call_capacity("mutation") == 2
                for outcome in outcomes:
                    await sampler.record_reward(outcome.task_id, 0.5)
                assert [r[2] for r in first.rewards] == ["a", "c"]
                assert [r[2] for r in second.rewards] == ["b"]
                assert await sampler.sample_all([]) == []
            finally:
                gate.set()
    asyncio.run(asyncio.wait_for(run(), WAIT))


def test_waiting_submitter_blocks_batch_and_cancellation_releases_reservation():
    async def run():
        gate = threading.Event()
        worker = Worker(gate)
        async with AsyncLLMSamplerController([worker], queue_capacity=1, max_backlog=1, max_calls_by_role={"mutation": 3}) as sampler:
            await sampler.submit(request("old"))
            assert await asyncio.to_thread(worker.started.wait, WAIT)
            pending = asyncio.create_task(sampler.submit(request("waiting")))
            await asyncio.sleep(0)
            assert sampler.remaining_role_call_capacity("mutation") == 1
            gate.set()
            assert [o.request_id for o in await sampler.collect(wait=True)] == ["old"]
            with pytest.raises(RuntimeError, match="batch|outstanding"):
                await sampler.sample_all([request("new")])
            pending.cancel()
            with pytest.raises(asyncio.CancelledError):
                await pending
            assert sampler.remaining_role_call_capacity("mutation") == 2
            assert [o.request_id for o in await sampler.sample_all([request("new")])] == ["new"]
    asyncio.run(asyncio.wait_for(run(), WAIT))


def test_cancelled_batch_releases_guard_but_keeps_submitted_work_collectable():
    async def run():
        gate = threading.Event()
        worker = Worker(gate)
        async with AsyncLLMSamplerController([worker], queue_capacity=1, max_backlog=1, max_calls_by_role={"mutation": 3}) as sampler:
            batch = asyncio.create_task(sampler.sample_all([request("a"), request("b")]))
            try:
                assert await asyncio.to_thread(worker.started.wait, WAIT)
                batch.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await batch
                assert sampler.remaining_role_call_capacity("mutation") == 2
                with pytest.raises(RuntimeError, match="batch|outstanding"):
                    await sampler.sample_all([request("c")])
                gate.set()
                assert [o.request_id for o in await sampler.collect(wait=True)] == ["a"]
                outcomes = await sampler.sample_all([request("c")])
                assert [o.request_id for o in outcomes] == ["c"]
                assert sampler.remaining_role_call_capacity("mutation") == 1
            finally:
                gate.set()
    asyncio.run(asyncio.wait_for(run(), WAIT))


def test_submission_error_keeps_batch_guard_through_iterator_cleanup():
    cleaning = threading.Event()
    release = threading.Event()

    def requests():
        try:
            yield request("a")
            yield request("a")
        finally:
            cleaning.set()
            assert release.wait(WAIT)

    async def run():
        worker = Worker()
        async with AsyncLLMSamplerController([worker], queue_capacity=1) as sampler:
            batch = asyncio.create_task(sampler.sample_all(requests()))
            try:
                assert await asyncio.to_thread(cleaning.wait, WAIT)
                with pytest.raises(RuntimeError, match="batch is active"):
                    await sampler.collect(wait=True)
                with pytest.raises(RuntimeError, match="batch is active"):
                    await sampler.submit(request("outside"))
                with pytest.raises(RuntimeError, match="batch is active"):
                    await sampler.sample_all([])
            finally:
                release.set()
                with pytest.raises(ValueError, match="duplicate"):
                    await batch
            remaining = await sampler.collect(wait=True)
            assert [o.request_id for o in remaining] == ["a"]
            assert [o.request_id for o in await sampler.sample_all([request("b")])] == ["b"]
    asyncio.run(asyncio.wait_for(run(), WAIT))
