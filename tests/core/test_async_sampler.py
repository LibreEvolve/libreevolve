"""Offline tests for the bounded asyncio LLM sampler controller.

Fake samplers stand in for providers; ordering is forced with threading events
that have bounded timeouts, and time comes from a counter clock. No test sleeps
for timing or makes network or model calls.
"""

from __future__ import annotations

import asyncio
from contextvars import ContextVar
import itertools
import threading

import pytest

from libreevolve.core.async_evaluator import interval_overlap_summary
from libreevolve.core.async_sampler import (
    STATUS_CANCELLED,
    STATUS_FAILED,
    STATUS_SUCCEEDED,
    AsyncLLMSamplerController,
    SamplerClosed,
    SamplerRequest,
    validate_async_sampler_report,
)
from libreevolve.llm.ensemble import LLMEnsemble

WAIT = 5.0


class CounterClock:
    """Thread-safe monotonic counter: every reading is strictly larger."""

    def __init__(self) -> None:
        self._counter = itertools.count()
        self._lock = threading.Lock()

    def __call__(self) -> float:
        with self._lock:
            return float(next(self._counter))


class FakeLLM:
    """A worker-owned sampler with gates, call history and reward capture."""

    def __init__(self, name: str, *, gates: dict[str, threading.Event] | None = None):
        self.name = name
        self.gates = gates or {}
        self.started: dict[str, threading.Event] = {}
        self.call_history: list[dict] = []
        self.rewards: list[tuple[int, float, str | None]] = []
        self.namespace: str | None = None
        self.events: list[str] = []
        self.backends = [object()]
        self._lock = threading.Lock()

    def set_call_id_namespace(self, namespace: str) -> None:
        self.namespace = namespace

    def started_event(self, prompt: str) -> threading.Event:
        with self._lock:
            return self.started.setdefault(prompt, threading.Event())

    def generate(self, prompt: str, role: str = "mutation") -> tuple[str, int]:
        self.started_event(prompt).set()
        gate = self.gates.get(prompt)
        if gate is not None:
            assert gate.wait(WAIT), f"gate for {prompt!r} was never opened"
        if prompt.startswith("fail"):
            self.call_history.append({"id": f"{self.namespace}:{prompt}", "status": "error"})
            raise RuntimeError(f"provider failed for {prompt}")
        if prompt.startswith("bad"):
            return prompt, "not-an-index"  # type: ignore[return-value]
        call_id = f"{self.namespace}:{prompt}"
        self.call_history.append({"id": call_id, "status": "ok", "role": role})
        self.events.append(f"generate:{prompt}")
        return f"{self.name}:{prompt}", 0

    def record_reward(self, idx: int, reward: float, call_id: str | None = None) -> dict:
        self.rewards.append((idx, reward, call_id))
        self.events.append(f"reward:{call_id}")
        return {"record_type": "reward", "call_id": call_id, "reward": reward}


def _request(index: int, prompt: str | None = None, role: str = "mutation") -> SamplerRequest:
    return SamplerRequest(request_id=f"req-{index}", prompt=prompt or f"p{index}", role=role)


async def _wait_started(llm: FakeLLM, prompt: str) -> None:
    assert await asyncio.to_thread(llm.started_event(prompt).wait, WAIT)


def test_overlapping_workers_merge_in_submission_order():
    async def scenario():
        gate = threading.Event()
        slow = FakeLLM("w0", gates={"p0": gate})
        fast = FakeLLM("w1")
        controller = AsyncLLMSamplerController(
            [slow, fast], queue_capacity=4, clock=CounterClock()
        )
        async with controller:
            await controller.submit(_request(0))
            await controller.submit(_request(1))
            await _wait_started(slow, "p0")
            await _wait_started(fast, "p1")
            # p1 finishes first; collect still holds it behind p0.
            while controller.snapshot()["completion_order"] != [1]:
                await asyncio.sleep(0)
            assert await controller.collect() == []
            gate.set()
            outcomes = []
            while len(outcomes) < 2:
                outcomes.extend(await controller.collect(wait=True))
        return controller, outcomes, slow, fast

    controller, outcomes, slow, fast = asyncio.run(scenario())
    assert [outcome.sequence for outcome in outcomes] == [0, 1]
    assert [outcome.merge_order for outcome in outcomes] == [0, 1]
    assert [outcome.response for outcome in outcomes] == ["w0:p0", "w1:p1"]
    assert [outcome.worker_id for outcome in outcomes] == [
        "llm_sampler:local:000",
        "llm_sampler:local:001",
    ]
    assert outcomes[0].mutation_call == {
        "id": "async_sampler_000:p0",
        "status": "ok",
        "role": "mutation",
    }
    assert (slow.namespace, fast.namespace) == ("async_sampler_000", "async_sampler_001")
    report = controller.snapshot()
    assert report["validation"] == {
        "schema": report["schema"],
        "ok": True,
        "issues": [],
    }
    assert report["completion_order"] == [1, 0]
    assert report["max_running_observed"] == 2
    assert report["overlapping_pair_count"] == 1
    assert report["interval_overlap"]["max_concurrency"] == 2
    assert report["interval_overlap"]["overlapping_pair_count"] == 1
    assert report["interval_overlap"]["compression_ratio"] > 1.0
    assert [row["submission_order"] for row in report["merge_records"]] == [0, 1]


def test_dispatch_is_deterministic_modulo_worker_count():
    async def scenario():
        llms = [FakeLLM("a"), FakeLLM("b"), FakeLLM("c")]
        async with AsyncLLMSamplerController(llms, queue_capacity=8) as controller:
            outcomes = await controller.sample_all(_request(index) for index in range(7))
        return outcomes, llms

    outcomes, llms = asyncio.run(scenario())
    assert [outcome.sequence for outcome in outcomes] == list(range(7))
    assert [outcome.worker_id[-1] for outcome in outcomes] == ["0", "1", "2"] * 2 + ["0"]
    assert [len(llm.call_history) for llm in llms] == [3, 2, 2]


@pytest.mark.parametrize(("queue_capacity", "max_backlog"), [(1, 8), (4, 1)])
def test_sample_all_pulls_requests_only_with_capacity(queue_capacity, max_backlog):
    async def scenario():
        llm = FakeLLM("solo")
        async with AsyncLLMSamplerController(
            [llm], queue_capacity=queue_capacity, max_backlog=max_backlog
        ) as controller:
            loop = asyncio.get_running_loop()
            loop_thread = threading.current_thread()

            async def report():
                return controller.snapshot()

            def requests():
                for i in range(12):
                    assert threading.current_thread() is not loop_thread
                    if i == 1:
                        assert llm.started_event("p0").wait(WAIT)
                    state = asyncio.run_coroutine_threadsafe(report(), loop).result(WAIT)
                    assert state["submitted_count"] == i
                    assert state["queue"]["queued_count"] < queue_capacity
                    assert state["uncollected_count"] < max_backlog
                    yield _request(i)

            outcomes = await asyncio.wait_for(controller.sample_all(requests()), WAIT)
            assert [outcome.sequence for outcome in outcomes] == list(range(12))

    asyncio.run(scenario())


@pytest.mark.parametrize("accepted", [1, 2], ids=["backlog", "queue"])
@pytest.mark.parametrize("more", [False, True])
def test_sample_all_close_at_capacity(accepted, more):
    async def scenario():
        release = threading.Event()
        llm = FakeLLM("solo", gates={"p0": release})
        controller = AsyncLLMSamplerController(
            [llm], queue_capacity=1, max_backlog=1 if accepted == 1 else 4
        )
        requests = [_request(i) for i in range(accepted + more)]
        batch = asyncio.create_task(controller.sample_all(requests))
        try:
            await _wait_started(llm, "p0")
            async with controller._condition:
                await controller._condition.wait_for(
                    lambda: controller.snapshot()["submitted_count"] == accepted
                )
            # Start shutdown before the blocked generation can finish.
            asyncio.get_running_loop().call_soon(release.set)
            await controller.aclose()
        finally:
            release.set()

        if more:
            with pytest.raises(SamplerClosed):
                await batch
        else:
            outcomes = await batch
            assert [outcome.request for outcome in outcomes] == requests
            assert all(outcome.status == STATUS_SUCCEEDED for outcome in outcomes)
            assert await controller.collect() == []
        assert controller.snapshot()["submitted_count"] == accepted

    asyncio.run(asyncio.wait_for(scenario(), WAIT))


def test_sample_all_iteration_failure_releases_ownership_and_preserves_work():
    async def scenario():
        async with AsyncLLMSamplerController([FakeLLM("solo")], queue_capacity=1) as controller:
            def requests():
                yield _request(0)
                raise ValueError("iteration failed")

            with pytest.raises(ValueError, match="iteration failed"):
                await asyncio.wait_for(controller.sample_all(requests()), WAIT)
            remaining = await controller.collect(wait=True)
            assert [outcome.sequence for outcome in remaining] == [0]
            assert await controller.sample_all([]) == []

    asyncio.run(scenario())


def test_submit_waits_for_bounded_queue_capacity():
    async def scenario():
        gate = threading.Event()
        llm = FakeLLM("solo", gates={"p0": gate})
        controller = AsyncLLMSamplerController([llm], queue_capacity=1, max_backlog=8)
        async with controller:
            await controller.submit(_request(0))
            await _wait_started(llm, "p0")  # p0 left the queue
            await controller.submit(_request(1))  # fills the queue
            blocked = asyncio.create_task(controller.submit(_request(2)))
            for _ in range(20):
                await asyncio.sleep(0)
            assert not blocked.done()
            assert controller.snapshot()["queue"]["queued_count"] == 1
            gate.set()
            ticket = await blocked
            outcomes = []
            while len(outcomes) < 3:
                outcomes.extend(await controller.collect(wait=True))
        return controller, ticket, outcomes

    controller, ticket, outcomes = asyncio.run(scenario())
    assert ticket.sequence == 2
    assert [outcome.status for outcome in outcomes] == [STATUS_SUCCEEDED] * 3
    report = controller.snapshot()
    assert report["queue"]["max_observed_depth"] == 1
    assert report["queue"]["backpressure_wait_count"] == 1
    assert report["validation"]["ok"] is True


def test_submit_waits_for_uncollected_backlog():
    async def scenario():
        llm = FakeLLM("solo")
        controller = AsyncLLMSamplerController([llm], queue_capacity=4, max_backlog=2)
        async with controller:
            await controller.submit(_request(0))
            await controller.submit(_request(1))
            blocked = asyncio.create_task(controller.submit(_request(2)))
            for _ in range(20):
                await asyncio.sleep(0)
            assert not blocked.done()
            first = await controller.collect(wait=True)
            await blocked
            rest = []
            while len(first) + len(rest) < 3:
                rest.extend(await controller.collect(wait=True))
        return first + rest

    outcomes = asyncio.run(scenario())
    assert [outcome.sequence for outcome in outcomes] == [0, 1, 2]


def test_failure_is_returned_in_order_with_call_telemetry():
    async def scenario():
        llm = FakeLLM("solo")
        async with AsyncLLMSamplerController([llm], queue_capacity=4) as controller:
            outcomes = await controller.sample_all(
                [_request(0, "fail-0"), _request(1), _request(2, "bad-2")]
            )
        return controller, outcomes

    controller, outcomes = asyncio.run(scenario())
    assert [outcome.status for outcome in outcomes] == [
        STATUS_FAILED,
        STATUS_SUCCEEDED,
        STATUS_FAILED,
    ]
    assert isinstance(outcomes[0].error, RuntimeError)
    assert outcomes[0].call_records == ({"id": "async_sampler_000:fail-0", "status": "error"},)
    assert outcomes[2].error_type == "TypeError"
    report = controller.snapshot()
    assert report["status_counts"] == {
        STATUS_CANCELLED: 0,
        STATUS_FAILED: 2,
        STATUS_SUCCEEDED: 1,
    }
    assert report["worker_records"][0]["failed_count"] == 2
    assert report["validation"]["ok"] is True


def test_base_exception_from_provider_reraises_at_its_merge_position():
    class Interrupting(FakeLLM):
        def generate(self, prompt, role="mutation"):
            if prompt == "p1":
                raise KeyboardInterrupt
            return super().generate(prompt, role)

    async def scenario():
        llm = Interrupting("solo")
        async with AsyncLLMSamplerController([llm], queue_capacity=4) as controller:
            for index in range(3):
                await controller.submit(_request(index))
            while controller.snapshot()["finished_count"] < 3:
                await asyncio.sleep(0)
            first = await controller.collect()
            with pytest.raises(KeyboardInterrupt):
                await controller.collect()
            last = await controller.collect()
        return first, last

    first, last = asyncio.run(scenario())
    assert [outcome.sequence for outcome in first] == [0]
    assert [outcome.sequence for outcome in last] == [2]


def test_global_role_limits_are_reserved_across_workers():
    async def scenario():
        controller = AsyncLLMSamplerController(
            [FakeLLM("a"), FakeLLM("b")],
            queue_capacity=4,
            max_calls_by_role={"mutation": 2, "eval:*": 1},
        )
        async with controller:
            await controller.submit(_request(0))
            await controller.submit(_request(1))
            assert controller.remaining_role_call_capacity("mutation") == 0
            with pytest.raises(RuntimeError, match="budget exhausted before mutation"):
                await controller.submit(_request(2))
            await controller.submit(_request(3, role="eval:judge"))
            with pytest.raises(RuntimeError, match="budget exhausted before eval:other"):
                await controller.submit(_request(4, role="eval:other"))
            assert controller.remaining_role_call_capacity("summary") is None
            outcomes = []
            while len(outcomes) < 3:
                outcomes.extend(await controller.collect(wait=True))
        return controller

    report = asyncio.run(scenario()).snapshot()
    assert report["role_call_limits"]["reserved_calls_by_role"] == {
        "eval:judge": 1,
        "mutation": 2,
    }
    assert report["submitted_count"] == 3


def test_cancelled_wait_releases_role_reservation():
    async def scenario():
        gate = threading.Event()
        llm = FakeLLM("solo", gates={"p0": gate})
        controller = AsyncLLMSamplerController(
            [llm], queue_capacity=1, max_backlog=1, max_calls_by_role={"mutation": 2}
        )
        async with controller:
            await controller.submit(_request(0))
            blocked = asyncio.create_task(controller.submit(_request(1)))
            for _ in range(10):
                await asyncio.sleep(0)
            assert controller.remaining_role_call_capacity("mutation") == 0
            blocked.cancel()
            with pytest.raises(asyncio.CancelledError):
                await blocked
            assert controller.remaining_role_call_capacity("mutation") == 1
            gate.set()
            await controller.collect(wait=True)
            ticket = await controller.submit(_request(1))  # same id is free again
            await controller.collect(wait=True)
        return ticket

    assert asyncio.run(scenario()).sequence == 1


def test_rewards_run_on_owner_worker_after_its_generation():
    async def scenario():
        gate = threading.Event()
        w0 = FakeLLM("w0", gates={"p2": gate})
        w1 = FakeLLM("w1")
        controller = AsyncLLMSamplerController([w0, w1], queue_capacity=4)
        async with controller:
            await controller.submit(_request(0))
            await controller.submit(_request(1))
            first = await controller.collect(wait=True)
            while len(first) < 2:
                first.extend(await controller.collect(wait=True))
            with pytest.raises(ValueError, match="unknown"):
                await controller.record_reward("llm_sampler_call:99999999", 1.0)
            await controller.submit(_request(2))  # worker 0 again, gated
            await _wait_started(w0, "p2")
            reward = asyncio.create_task(controller.record_reward(first[0].task_id, 0.5))
            for _ in range(20):
                await asyncio.sleep(0)
            assert not reward.done()  # queued behind p2 on worker 0
            gate.set()
            event = await reward
            with pytest.raises(ValueError, match="already rewarded"):
                await controller.record_reward(first[0].task_id, 0.5)
            await controller.collect(wait=True)
            await controller.submit(_request(3))
            while controller.snapshot()["finished_count"] < 4:
                await asyncio.sleep(0)
            with pytest.raises(ValueError, match="not been merged"):
                await controller.record_reward("llm_sampler_call:00000003", 1.0)
            await controller.collect(wait=True)
        return controller, event, w0, w1

    controller, event, w0, w1 = asyncio.run(scenario())
    assert event == {"record_type": "reward", "call_id": "async_sampler_000:p0", "reward": 0.5}
    assert w0.events == ["generate:p0", "generate:p2", "reward:async_sampler_000:p0"]
    assert w1.rewards == []
    report = controller.snapshot()
    assert report["reward_count"] == 1
    assert report["worker_records"][0]["rewarded_count"] == 1


def test_close_with_cancel_pending_cancels_queued_requests():
    async def scenario():
        gate = threading.Event()
        llm = FakeLLM("solo", gates={"p0": gate})
        controller = AsyncLLMSamplerController([llm], queue_capacity=4)
        await controller.start()
        await controller.submit(_request(0))
        await _wait_started(llm, "p0")
        await controller.submit(_request(1))
        await controller.submit(_request(2))
        closing = asyncio.create_task(controller.aclose(cancel_pending=True))
        for _ in range(10):
            await asyncio.sleep(0)
        with pytest.raises(SamplerClosed):
            await controller.submit(_request(3))
        gate.set()  # the running call must still finish
        report = await closing
        outcomes = await controller.collect()
        for outcome in outcomes:
            outcome.execution["budgets"].clear()
        for record in controller.snapshot()["task_records"]:
            assert record["budgets"]["max_attempts"] == 1
        return report, outcomes, llm

    report, outcomes, llm = asyncio.run(scenario())
    assert [outcome.status for outcome in outcomes] == [
        STATUS_SUCCEEDED,
        STATUS_CANCELLED,
        STATUS_CANCELLED,
    ]
    assert [record["id"] for record in llm.call_history] == ["async_sampler_000:p0"]
    assert report["validation"]["ok"] is True
    assert report["status"] == "terminal_async_llm_sampler_controller_drained"


def test_exception_in_context_is_preserved_and_queue_cancelled():
    class Boom(Exception):
        pass

    async def scenario():
        gate = threading.Event()
        llm = FakeLLM("solo", gates={"p0": gate})
        controller = AsyncLLMSamplerController([llm], queue_capacity=4)
        with pytest.raises(Boom):
            async with controller:
                await controller.submit(_request(0))
                await controller.submit(_request(1))
                await _wait_started(llm, "p0")
                gate.set()
                raise Boom
        return controller

    report = asyncio.run(scenario()).snapshot()
    assert report["status_counts"][STATUS_CANCELLED] == 1
    assert report["close_error"] is None


def test_works_with_real_ensembles_on_fake_backends():
    class EchoBackend:
        def __init__(self, tag: str) -> None:
            self.tag = tag

        def generate(self, prompt: str, **kwargs) -> str:
            return f"{self.tag}:{prompt}"

    async def scenario():
        ensembles = [LLMEnsemble([EchoBackend("a")]), LLMEnsemble([EchoBackend("b")])]
        async with AsyncLLMSamplerController(ensembles, queue_capacity=2) as controller:
            outcomes = await controller.sample_all(_request(index) for index in range(4))
            event = await controller.record_reward(outcomes[1].task_id, 1.0)
        return outcomes, event, ensembles

    outcomes, event, ensembles = asyncio.run(scenario())
    assert [outcome.response for outcome in outcomes] == ["a:p0", "b:p1", "a:p2", "b:p3"]
    assert all(outcome.mutation_call is not None for outcome in outcomes)
    call_ids = [outcome.mutation_call["id"] for outcome in outcomes]
    assert len(set(call_ids)) == 4  # per-worker namespaces keep ids distinct
    assert event["call_id"] == outcomes[1].mutation_call["id"]
    assert ensembles[1].scheduler_state["wins"] == [1.0]


@pytest.mark.parametrize(
    ("make_llms", "kwargs", "message"),
    [
        (lambda: [], {"queue_capacity": 1}, "at least one sampler"),
        (lambda: [object()], {"queue_capacity": 1}, "must provide generate"),
        (lambda: [FakeLLM("a")], {"queue_capacity": 0}, "queue_capacity"),
        (lambda: [FakeLLM("a")], {"queue_capacity": True}, "queue_capacity"),
        (lambda: [FakeLLM("a"), FakeLLM("b")], {"queue_capacity": 1, "max_backlog": 1}, "max_backlog"),
        (lambda: [FakeLLM("a")], {"queue_capacity": 1, "max_calls_by_role": {"m*": 1}}, "wildcard"),
        (lambda: [FakeLLM("a")], {"queue_capacity": 1, "max_calls_by_role": {"m": 0}}, "positive"),
        (lambda: [FakeLLM("a")], {"queue_capacity": 1, "telemetry_limit": 0}, "telemetry_limit"),
    ],
)
def test_rejects_invalid_configuration(make_llms, kwargs, message):
    with pytest.raises(ValueError, match=message):
        AsyncLLMSamplerController(make_llms(), **kwargs)


def test_rejects_shared_llm_or_backend_and_bad_requests():
    shared = FakeLLM("shared")
    with pytest.raises(ValueError, match="distinct LLM"):
        AsyncLLMSamplerController([shared, shared], queue_capacity=1)
    a, b = FakeLLM("a"), FakeLLM("b")
    b.backends = list(a.backends)
    with pytest.raises(ValueError, match="share backend"):
        AsyncLLMSamplerController([a, b], queue_capacity=1)
    with pytest.raises(ValueError, match="prompt"):
        SamplerRequest(request_id="r", prompt="")

    async def duplicate():
        async with AsyncLLMSamplerController([FakeLLM("a")], queue_capacity=2) as controller:
            await controller.submit(_request(0))
            with pytest.raises(ValueError, match="duplicate request_id"):
                await controller.submit(_request(0))
            with pytest.raises(ValueError, match="SamplerRequest"):
                await controller.submit("prompt")  # type: ignore[arg-type]
            await controller.collect(wait=True)

    asyncio.run(duplicate())


def test_report_validator_rejects_overclaims_and_drift():
    async def scenario():
        async with AsyncLLMSamplerController([FakeLLM("a")], queue_capacity=1) as controller:
            await controller.sample_all([_request(0)])
        return controller.snapshot()

    report = asyncio.run(scenario())
    assert report["validation"]["ok"] is True

    def codes(mutated: dict) -> set[str]:
        return {item["code"] for item in validate_async_sampler_report(mutated)["issues"]}

    assert "distributed_overclaim" in codes({**report, "distributed": True})
    assert "resume_overclaim" in codes({**report, "pending_work_resume": True})
    assert "count_mismatch" in codes({**report, "submitted_count": 2})
    assert "worker_bound_exceeded" in codes({**report, "max_running_observed": 2})
    assert "nondeterministic_merge_order" in codes(
        {**report, "merge_records": [{"merge_order": 0, "submission_order": 1}]}
    )
    assert "not_terminal" in codes({**report, "status": "async_llm_sampler_controller_running"})
    assert "queue_bound_exceeded" in codes(
        {**report, "queue": {**report["queue"], "max_observed_depth": 2}}
    )
    assert codes("nope") == {"invalid_report"}  # type: ignore[arg-type]


def test_running_controller_report_is_not_terminal():
    async def scenario():
        controller = AsyncLLMSamplerController([FakeLLM("a")], queue_capacity=1)
        await controller.start()
        running = controller.snapshot()
        await controller.aclose()
        return running

    running = asyncio.run(scenario())
    assert {issue["code"] for issue in running["validation"]["issues"]} >= {
        "not_terminal",
        "worker_not_stopped",
    }


def test_interval_overlap_summary_counts_strict_overlap_only():
    summary = interval_overlap_summary([(0.0, 2.0), (1.0, 3.0), (3.0, 4.0), (5.0, 5.0)])
    assert summary["max_concurrency"] == 2
    assert summary["overlapping_pair_count"] == 1
    assert summary["union_length"] == 4.0
    assert summary["interval_sum"] == 5.0
    assert summary["compression_ratio"] == pytest.approx(1.25)
    assert interval_overlap_summary([])["compression_ratio"] is None
    with pytest.raises(ValueError, match="finishes before"):
        interval_overlap_summary([(2.0, 1.0)])
    with pytest.raises(ValueError, match="finite"):
        interval_overlap_summary([(0.0, float("inf"))])


@pytest.mark.parametrize("accepted", [1, 2])
def test_sample_all_surfaces_submission_errors_without_hanging(accepted):
    async def scenario():
        gate = threading.Event()
        llm = FakeLLM("a", gates={"p0": gate})
        requests = [_request(i) for i in range(accepted)]
        async with AsyncLLMSamplerController([llm], queue_capacity=accepted) as controller:
            try:
                with pytest.raises(ValueError, match="duplicate request_id"):
                    await controller.sample_all([*requests, _request(0, "other")])
                assert controller.snapshot()["queue"]["queued_count"] == accepted - 1
            finally:
                gate.set()
            outcomes = await controller.collect(wait=True)
            if len(outcomes) < accepted:
                outcomes.extend(await controller.collect(wait=True))
            assert [outcome.request for outcome in outcomes] == requests
            assert all(outcome.status == STATUS_SUCCEEDED for outcome in outcomes)

    asyncio.run(asyncio.wait_for(scenario(), WAIT))


@pytest.mark.parametrize(
    "iteration_error", [None, ValueError, asyncio.CancelledError],
    ids=["budget", "iteration", "cancelled pull"],
)
def test_sample_all_propagates_ready_cancellation_before_error(iteration_error):
    pulling = threading.Event()
    finished = threading.Event()
    cancellation = asyncio.CancelledError("backend cancelled")

    class Sampler:
        def generate(self, prompt, *, role):
            assert pulling.wait(WAIT)
            raise cancellation

    def requests():
        yield _request(0)
        pulling.set()
        assert finished.wait(WAIT)
        if iteration_error:
            raise iteration_error("iteration failed")
        yield _request(1)

    async def scenario():
        async with AsyncLLMSamplerController(
            [Sampler()], queue_capacity=2, max_calls_by_role={"mutation": 1},
            execution_record_sink=lambda record: finished.set(),
        ) as controller:
            with pytest.raises(asyncio.CancelledError) as caught:
                await controller.sample_all(requests())
            assert caught.value is cancellation
            assert controller.snapshot()["merge_count"] == 1

    asyncio.run(asyncio.wait_for(scenario(), WAIT))


@pytest.mark.parametrize("cancel_pull", [False, True])
def test_batch_closes_iterator_on_producer(cancel_pull):
    owner = ContextVar("owner", default=None)
    lock = threading.RLock()
    pulling = threading.Event()
    resume = threading.Event()
    closed = threading.Event()
    cleanup = []

    def requests():
        token = owner.set(threading.get_ident())
        with lock:
            try:
                yield _request(0)
                pulling.set()
                if cancel_pull:
                    assert resume.wait(WAIT)
                yield _request(0)
                yield _request(2)
            finally:
                cleanup.append(owner.get() == threading.get_ident())
                owner.reset(token)
                closed.set()

    async def scenario():
        source = requests()  # Keep a reference so cleanup cannot rely on GC.
        async with AsyncLLMSamplerController([FakeLLM("a")], queue_capacity=2) as controller:
            batch = asyncio.create_task(controller.sample_all(source))
            if cancel_pull:
                try:
                    assert await asyncio.to_thread(pulling.wait, WAIT)
                    batch.cancel()
                    with pytest.raises(asyncio.CancelledError):
                        await batch
                    # Detached cleanup must not keep the batch guard.
                    assert not closed.is_set()
                    remaining = await controller.collect(wait=True)
                    assert [outcome.sequence for outcome in remaining] == [0]
                finally:
                    resume.set()
                assert await asyncio.to_thread(closed.wait, WAIT)
            else:
                with pytest.raises(ValueError, match="duplicate"):
                    await batch
            assert cleanup == [True]
            assert lock.acquire(timeout=WAIT)
            lock.release()
            assert owner.get() is None

    asyncio.run(asyncio.wait_for(scenario(), 2 * WAIT))
