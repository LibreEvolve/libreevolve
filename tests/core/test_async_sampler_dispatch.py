from concurrent.futures import Future
from contextvars import ContextVar
import asyncio
import threading

import pytest

from libreevolve.core.async_sampler import AsyncLLMSamplerController, SamplerRequest
from libreevolve.core.async_sampler_dispatch import ControllerSamplerDispatcher


class FakeSampler:
    def __init__(self, index, barrier, second_done):
        self.index = index
        self.barrier = barrier
        self.second_done = second_done
        self.call_history = []
        self.rewards = []
        self.namespace = ""

    def set_call_id_namespace(self, namespace):
        self.namespace = namespace

    def generate(self, prompt, *, role):
        if prompt in ("first", "second"):
            self.barrier.wait(timeout=5)
            if prompt == "first":
                assert self.second_done.wait(timeout=5)
        call_id = f"{self.namespace}:{prompt}"
        self.call_history.append({"id": call_id, "role": role})
        return prompt, self.index

    def record_reward(self, backend_idx, reward, call_id):
        self.rewards.append((backend_idx, reward, call_id))
        return {"call_id": call_id, "reward": reward}


def test_batches_overlap_order_and_reward_ownership():
    barrier = threading.Barrier(2)
    second_done = threading.Event()
    samplers = []

    def factory():
        sampler = FakeSampler(len(samplers), barrier, second_done)
        samplers.append(sampler)
        return sampler

    with ControllerSamplerDispatcher(factory, worker_count=2, queue_capacity=1) as dispatch:
        async def release_first_after_second():
            import asyncio

            async with asyncio.timeout(5):
                while dispatch._controller.snapshot()["finished_count"] < 1:
                    await asyncio.sleep(0.001)
                second_done.set()

        import asyncio

        release = asyncio.run_coroutine_threadsafe(release_first_after_second(), dispatch._loop)
        outcomes = dispatch.sample_all([SamplerRequest("a", "first"), SamplerRequest("b", "second")])
        release.result(timeout=5)
        assert [item.response for item in outcomes] == ["first", "second"]
        assert [item.sequence for item in outcomes] == [0, 1]
        dispatch.record_reward(outcomes[1].task_id, 0.75)
        dispatch.record_reward(outcomes[0].task_id, 0.25)
        more = dispatch.sample_all([SamplerRequest(str(i), str(i)) for i in range(8)])
        assert [item.response for item in more] == [str(i) for i in range(8)]
        with pytest.raises(ValueError):
            dispatch.record_reward(outcomes[0].task_id, 1)
    assert samplers[0].rewards == [(0, 0.25, "async_sampler_000:first")]
    assert samplers[1].rewards == [(1, 0.75, "async_sampler_001:second")]
    report = dispatch.controller_report()
    assert report["validation"]["ok"]
    assert report["completion_order"][:2] == [1, 0]
    assert report["overlap_verification"]["overlap_observed"]
    assert report["queue"]["max_observed_depth"] <= 1
    assert not dispatch._thread.is_alive()
    assert dispatch._loop.is_closed()


def test_live_report_edits_do_not_affect_shutdown():
    with ControllerSamplerDispatcher(
        lambda: FakeSampler(0, None, None), worker_count=1, queue_capacity=1
    ) as dispatch:
        dispatch.sample_all([SamplerRequest("a", "prompt")])
        live = dispatch.controller_report()
        del live["merge_records"][0]["submission_order"]
        live["task_records"][0]["budgets"]["max_attempts"] = 0
        live["task_records"][0]["attempts"].clear()

    final = dispatch.controller_report()
    assert final["validation"]["ok"]
    assert final["merge_records"][0]["submission_order"] == 0
    assert final["task_records"][0]["budgets"]["max_attempts"] == 1
    assert len(final["task_records"][0]["attempts"]) == 1


def test_final_report_is_independent_on_every_read():
    dispatch = ControllerSamplerDispatcher(
        lambda: FakeSampler(0, None, None), worker_count=1, queue_capacity=1
    )
    dispatch.sample_all([SamplerRequest("a", "prompt")])
    closed = dispatch.close()
    closed["submitted_count"] = 777
    closed["task_records"][0]["budgets"].clear()

    report = dispatch.controller_report()
    assert report["submitted_count"] == 1
    assert report["task_records"][0]["budgets"]["max_attempts"] == 1
    report["validation"]["ok"] = False
    assert dispatch.close()["validation"]["ok"]


def test_shared_sampler_is_rejected():
    shared = FakeSampler(0, None, None)
    with pytest.raises(ValueError, match="distinct"):
        ControllerSamplerDispatcher(lambda: shared, worker_count=2, queue_capacity=1)


def test_startup_failure_stops_loop(monkeypatch):
    async def fail(self):
        await self.start()
        raise RuntimeError("startup")

    monkeypatch.setattr(AsyncLLMSamplerController, "__aenter__", fail)
    dispatch = ControllerSamplerDispatcher(lambda: FakeSampler(0, None, None), worker_count=1, queue_capacity=1)
    with pytest.raises(RuntimeError, match="startup"):
        dispatch.start()
    assert dispatch._loop.is_closed()
    assert not dispatch._thread.is_alive()


def test_exception_preserved_if_shutdown_fails(monkeypatch):
    dispatch = ControllerSamplerDispatcher(lambda: FakeSampler(0, None, None), worker_count=1, queue_capacity=1)
    original_close = dispatch._controller.aclose

    async def fail_close(**kwargs):
        await original_close(**kwargs)
        raise RuntimeError("shutdown")

    monkeypatch.setattr(dispatch._controller, "aclose", fail_close)
    with pytest.raises(KeyboardInterrupt, match="stop"):
        with dispatch:
            raise KeyboardInterrupt("stop")
    assert dispatch._loop.is_closed()
    assert not dispatch._thread.is_alive()


def test_submission_error_does_not_leave_loop_running():
    dispatch = ControllerSamplerDispatcher(lambda: FakeSampler(0, None, None), worker_count=1, queue_capacity=1)
    with pytest.raises(ValueError, match="duplicate"):
        with dispatch:
            dispatch.sample_all([SamplerRequest("same", "one"), SamplerRequest("same", "two")])
    assert dispatch._loop.is_closed()
    assert not dispatch._thread.is_alive()


class RequestID(str):
    def __new__(cls, prefix, number):
        return super().__new__(cls, f"{prefix}{number}")


def test_scalar_subclasses_do_not_strand_collection_or_close():
    class Count(int):
        def __new__(cls, value, unit):
            return super().__new__(cls, value)

    class Seconds(float):
        def __new__(cls, value, unit):
            return super().__new__(cls, value)

    class Sampler(FakeSampler):
        def generate(self, prompt, *, role):
            self.call_history.append({"id": RequestID("call", 1)})
            return prompt, Count(0, "index")

    role = RequestID("role", 1)
    dispatch = ControllerSamplerDispatcher(
        lambda: Sampler(0, None, None), worker_count=1, queue_capacity=Count(1, "job"),
        max_calls_by_role={role: Count(2, "calls")},
    )
    request = SamplerRequest(
        RequestID("job", 1), "prompt", role=role, max_attempts=Count(2, "tries"),
        deadline_sec=Seconds(30, "s"), max_queue_wait_sec=Count(30, "s"),
    )
    outcome, = _in_thread(lambda: dispatch.sample_all([request])).result(timeout=5)
    assert outcome.request is request
    event = _in_thread(lambda: dispatch.record_reward(outcome.task_id, 1)).result(timeout=5)
    assert event["call_id"] == "call1"
    outcome.execution["budgets"].clear()
    outcome.execution["attempts"][0].clear()
    report = _in_thread(dispatch.close).result(timeout=5)
    assert report["validation"]["ok"]
    task = report["task_records"][0]
    assert task["request_id"] == report["merge_records"][0]["request_id"] == "job1"
    assert type(task["request_id"]) is type(task["role"]) is str
    assert type(report["merge_records"][0]["request_id"]) is str
    assert task["budgets"] == {"max_attempts": 2, "deadline_sec": 30, "max_queue_wait_sec": 30}
    assert task["attempts"][0]["attempt"] == 1


@pytest.mark.parametrize("explicit_start", [False, True])
def test_workers_ignore_startup_caller_context(explicit_start):
    caller = ContextVar("caller", default=None)
    seen = []

    class Sampler(FakeSampler):
        def generate(self, prompt, *, role):
            seen.append(("generate", caller.get()))
            return super().generate(prompt, role=role)

        def record_reward(self, *args):
            seen.append(("reward", caller.get()))
            return super().record_reward(*args)

    dispatch = ControllerSamplerDispatcher(
        lambda: Sampler(0, None, None), worker_count=1, queue_capacity=1
    )
    token = caller.set("startup")
    try:
        if explicit_start:
            dispatch.start()
        for name in ("A", "B"):
            caller.set(name)
            outcome, = dispatch.sample_all([SamplerRequest(name, name)])
            dispatch.record_reward(outcome.task_id, 1)
            assert caller.get() == name
    finally:
        caller.reset(token)
        dispatch.close()
    assert seen == [("generate", None), ("reward", None)] * 2


def test_cancel_pending_waits_for_running_backend_and_stops_thread():
    entered = threading.Event()
    release = threading.Event()
    calls = []

    class BlockingSampler:
        def generate(self, prompt, *, role):
            calls.append(prompt)
            entered.set()
            assert release.wait(timeout=5)
            return prompt, 0

    dispatch = ControllerSamplerDispatcher(BlockingSampler, worker_count=1, queue_capacity=4)
    dispatch.start()
    for i in range(3):
        request = SamplerRequest(RequestID("job", i), str(i))
        dispatch._call(lambda: dispatch._controller.submit(request))
    assert entered.wait(timeout=5)

    async def release_when_cancelled():
        import asyncio

        async with asyncio.timeout(5):
            while not dispatch._controller._cancel_pending:
                await asyncio.sleep(0.001)
            release.set()

    import asyncio

    releaser = asyncio.run_coroutine_threadsafe(release_when_cancelled(), dispatch._loop)
    report = _in_thread(lambda: dispatch.close(cancel_pending=True)).result(timeout=5)
    releaser.result(timeout=5)
    assert calls == ["0"]
    assert report["status_counts"]["cancelled"] == 2
    assert [row["request_id"] for row in report["task_records"]] == ["job0", "job1", "job2"]
    assert all(type(row["request_id"]) is str for row in report["task_records"])
    assert report["validation"]["ok"]
    assert dispatch._loop.is_closed()
    assert not dispatch._thread.is_alive()


def test_backend_interrupt_propagates_and_stops_loop():
    class InterruptingSampler:
        def generate(self, prompt, *, role):
            raise KeyboardInterrupt("backend interrupted")

    dispatch = ControllerSamplerDispatcher(InterruptingSampler, worker_count=1, queue_capacity=1)
    with pytest.raises(KeyboardInterrupt, match="backend interrupted"):
        dispatch.sample_all([SamplerRequest("a", "prompt")])
    assert dispatch._loop.is_closed()
    assert not dispatch._thread.is_alive()
    assert dispatch.controller_report()["validation"]["ok"]


def test_backend_cancellation_wakes_caller_and_closes_loop():
    cancellation = asyncio.CancelledError("backend cancelled")

    class Sampler:
        def generate(self, prompt, *, role):
            raise cancellation

    dispatch = ControllerSamplerDispatcher(Sampler, worker_count=1, queue_capacity=1)
    with pytest.raises(asyncio.CancelledError) as caught:
        _in_thread(lambda: dispatch.sample_all([SamplerRequest("a", "prompt")])).result(timeout=5)
    assert caught.value is cancellation
    assert dispatch.controller_report()["validation"]["ok"]
    assert dispatch._loop.is_closed()
    assert not dispatch._thread.is_alive()


def test_backend_reward_cancellation_wakes_caller_and_closes_loop():
    cancellation = asyncio.CancelledError("reward cancelled")

    class Sampler(FakeSampler):
        def __init__(self):
            super().__init__(0, None, None)

        def record_reward(self, backend_idx, reward, call_id):
            raise cancellation

    dispatch = ControllerSamplerDispatcher(Sampler, worker_count=1, queue_capacity=1)
    outcome = dispatch.sample_all([SamplerRequest("a", "prompt")])[0]
    with pytest.raises(asyncio.CancelledError) as caught:
        _in_thread(lambda: dispatch.record_reward(outcome.task_id, 1)).result(timeout=5)
    assert caught.value is cancellation
    assert dispatch.controller_report()["validation"]["ok"]
    assert dispatch._loop.is_closed()
    assert not dispatch._thread.is_alive()


@pytest.mark.parametrize("fail_close", [False, True])
def test_concurrent_close_waits_for_same_shutdown(monkeypatch, fail_close):
    entered = threading.Event()
    release = threading.Event()
    closing = threading.Event()
    failure = RuntimeError("shutdown failed")

    class Sampler:
        def generate(self, prompt, *, role):
            entered.set()
            assert release.wait(timeout=5)
            return prompt, 0

    dispatch = ControllerSamplerDispatcher(Sampler, worker_count=1, queue_capacity=1)
    dispatch.start()
    dispatch._call(lambda: dispatch._controller.submit(SamplerRequest("a", "prompt")))
    assert entered.wait(timeout=5)
    original_close = dispatch._controller.aclose

    async def close(**kwargs):
        closing.set()
        report = await original_close(**kwargs)
        if fail_close:
            raise failure
        return report

    monkeypatch.setattr(dispatch._controller, "aclose", close)
    first = _in_thread(lambda: dispatch.close(cancel_pending=True))
    try:
        assert closing.wait(timeout=5)
        second = _in_thread(dispatch.close)
        report = _in_thread(dispatch.controller_report)
        assert not first.done()
        with pytest.raises(TimeoutError):
            second.result(timeout=0.1)
        with pytest.raises(TimeoutError):
            report.result(timeout=0.1)
    finally:
        release.set()
    if fail_close:
        for result in (first, second):
            with pytest.raises(RuntimeError) as caught:
                result.result(timeout=5)
            assert caught.value is failure
    else:
        assert first.result(timeout=5) == second.result(timeout=5)
        assert first.result()["validation"]["ok"]
    assert report.result(timeout=5)["validation"]["ok"]
    assert dispatch._loop.is_closed()
    assert not dispatch._thread.is_alive()



def _in_thread(call):
    """Bound waits even if a regression strands a synchronous caller."""
    result = Future()

    def run():
        try:
            result.set_result(call())
        except BaseException as exc:
            result.set_exception(exc)

    threading.Thread(target=run, daemon=True).start()
    return result


@pytest.mark.parametrize("reward", [False, True])
def test_backend_report_during_shutdown_does_not_deadlock(monkeypatch, reward):
    entered = threading.Event()
    closing = threading.Event()
    observed = []

    class Sampler(FakeSampler):
        def __init__(self):
            super().__init__(0, None, None)

        def inspect(self):
            entered.set()
            assert closing.wait(5)
            try:
                dispatch.controller_report()
            except RuntimeError as exc:
                observed.append(str(exc))

        def generate(self, prompt, *, role):
            if not reward:
                self.inspect()
            return super().generate(prompt, role=role)

        def record_reward(self, *args):
            self.inspect()
            return super().record_reward(*args)

    dispatch = ControllerSamplerDispatcher(Sampler, worker_count=1, queue_capacity=1)
    if reward:
        outcome, = dispatch.sample_all([SamplerRequest("a", "prompt")])
        running = _in_thread(lambda: dispatch.record_reward(outcome.task_id, 1))
    else:
        running = _in_thread(lambda: dispatch.sample_all([SamplerRequest("a", "prompt")]))
    assert entered.wait(5)
    original = dispatch._controller.aclose

    async def close(**kwargs):
        closing.set()
        return await original(**kwargs)

    monkeypatch.setattr(dispatch._controller, "aclose", close)
    shutdown = _in_thread(dispatch.close)
    assert shutdown.result(timeout=5)["validation"]["ok"]
    running.result(timeout=5)
    assert observed == ["sampler dispatcher is closed"]
    assert dispatch._loop.is_closed()
    assert not dispatch._thread.is_alive()


@pytest.mark.parametrize("failure_read", [1, 2, 3])
@pytest.mark.parametrize("cancelled", [False, True])
def test_history_failure_finishes_job_and_closes_loop(failure_read, cancelled):
    failure = (asyncio.CancelledError if cancelled else OSError)("history unavailable")

    class Sampler:
        def __init__(self):
            self.reads = 0
            self.calls = 0

        @property
        def call_history(self):
            self.reads += 1
            if self.reads == failure_read:
                raise failure
            return []

        def generate(self, prompt, *, role):
            self.calls += 1
            return prompt, 0

    sampler = Sampler()
    dispatch = ControllerSamplerDispatcher(lambda: sampler, worker_count=1, queue_capacity=1)
    result = _in_thread(lambda: dispatch.sample_all([SamplerRequest("a", "prompt")]))
    if cancelled:
        with pytest.raises(asyncio.CancelledError) as caught:
            result.result(timeout=5)
        assert caught.value is failure
    else:
        outcome, = result.result(timeout=5)
        assert outcome.error is failure
        assert outcome.status == "failed"
    assert sampler.calls == (0 if failure_read == 1 else 1)
    report = _in_thread(dispatch.close).result(timeout=5)
    assert report["validation"]["ok"]
    assert report["status_counts"]["failed"] == 1
    assert dispatch._loop.is_closed()
    assert not dispatch._thread.is_alive()


def test_reward_accessor_failure_wakes_caller():
    failure = OSError("reward unavailable")

    class Sampler(FakeSampler):
        def __init__(self):
            super().__init__(0, None, None)

        @property
        def record_reward(self):
            raise failure

    dispatch = ControllerSamplerDispatcher(Sampler, worker_count=1, queue_capacity=1)
    outcome, = dispatch.sample_all([SamplerRequest("a", "prompt")])
    with pytest.raises(OSError) as caught:
        _in_thread(lambda: dispatch.record_reward(outcome.task_id, 1)).result(timeout=5)
    assert caught.value is failure
    assert dispatch._loop.is_closed()
    assert not dispatch._thread.is_alive()


def test_generator_can_read_live_report_on_calling_thread():
    with ControllerSamplerDispatcher(
        lambda: FakeSampler(0, None, None), worker_count=1, queue_capacity=1
    ) as dispatch:
        caller = threading.current_thread()

        def requests():
            assert threading.current_thread() is caller
            count = dispatch.controller_report()["submitted_count"]
            yield SamplerRequest(str(count), "one")

        (outcome,) = dispatch.sample_all(requests())
        assert outcome.request.request_id == "0"


@pytest.mark.parametrize(("queue_capacity", "max_backlog", "window"), [(1, 8, 2), (4, 1, 1)])
def test_generator_advances_with_capacity_on_calling_thread(queue_capacity, max_backlog, window):
    started = threading.Event()
    release = threading.Event()
    filled = threading.Event()
    pulled = []

    class Sampler:
        def generate(self, prompt, *, role):
            started.set()
            assert release.wait(timeout=5)
            return prompt, 0

    dispatch = ControllerSamplerDispatcher(
        Sampler, worker_count=1, queue_capacity=queue_capacity, max_backlog=max_backlog
    )

    def run():
        caller = threading.current_thread()

        def requests():
            for i in range(12):
                assert threading.current_thread() is caller
                if i == 1:
                    assert started.wait(timeout=5)
                report = dispatch.controller_report()
                assert report["submitted_count"] == i
                assert report["uncollected_count"] < max_backlog
                assert report["queue"]["queued_count"] < queue_capacity
                pulled.append(i)
                if len(pulled) == window:
                    filled.set()
                yield SamplerRequest(str(i), str(i))

        return dispatch.sample_all(requests())

    with dispatch:
        batch = _in_thread(run)
        try:
            assert filled.wait(timeout=5)
            assert started.wait(timeout=5)
            assert pulled == list(range(window))
        finally:
            release.set()
        outcomes = batch.result(timeout=5)
        assert [outcome.response for outcome in outcomes] == [str(i) for i in range(12)]
        assert dispatch.sample_all(iter(())) == []
    assert dispatch.controller_report()["validation"]["ok"]


def test_invalid_request_stops_iteration_without_pulling_another_item():
    dispatch = ControllerSamplerDispatcher(
        lambda: FakeSampler(0, None, None), worker_count=1, queue_capacity=1
    )

    def requests():
        yield None
        pytest.fail("consumed input after an invalid request")

    with pytest.raises(ValueError, match="request must be a SamplerRequest"):
        dispatch.sample_all(requests())
    assert dispatch.controller_report()["submitted_count"] == 0
    assert dispatch._loop.is_closed()


@pytest.mark.parametrize(("submitted", "close"), [(0, False), (1, False), (1, True)])
@pytest.mark.parametrize("error", [ValueError, asyncio.CancelledError])
def test_iteration_failure_closes_dispatcher(submitted, close, error):
    dispatch = ControllerSamplerDispatcher(
        lambda: FakeSampler(0, None, None), worker_count=1, queue_capacity=1
    )

    def requests():
        assert threading.current_thread() is not dispatch._thread
        if submitted:
            yield SamplerRequest("a", "one")
        if close:
            dispatch.close()
        raise error("iteration failed")

    with pytest.raises(error, match="iteration failed"):
        dispatch.sample_all(requests())
    report = dispatch.controller_report()
    assert report["submitted_count"] == report["finished_count"] == submitted
    assert report["validation"]["ok"]
    assert dispatch._loop.is_closed()
    assert not dispatch._thread.is_alive()


@pytest.mark.parametrize("more", [False, True])
def test_close_drains_submitted_work_while_generator_is_paused(more):
    dispatch = ControllerSamplerDispatcher(
        lambda: FakeSampler(0, None, None), worker_count=1, queue_capacity=1
    )
    paused = threading.Event()
    resume = threading.Event()

    def requests():
        yield SamplerRequest("a", "one")
        paused.set()
        assert resume.wait(timeout=5)
        if more:
            yield SamplerRequest("b", "two")

    batch = _in_thread(lambda: dispatch.sample_all(requests()))
    try:
        assert paused.wait(timeout=5)
        report = _in_thread(dispatch.close).result(timeout=5)
    finally:
        resume.set()
    if more:
        with pytest.raises(RuntimeError, match="sampler dispatcher is closed"):
            batch.result(timeout=5)
    else:
        assert [outcome.response for outcome in batch.result(timeout=5)] == ["one"]
    assert report["submitted_count"] == report["merge_count"] == 1
    assert report["validation"]["ok"]


@pytest.mark.parametrize("during_start", [True, False])
def test_overlapping_batch_rejected_without_disturbing_owner(monkeypatch, during_start):
    import asyncio

    entered = threading.Event()
    release = threading.Event()

    class Sampler:
        def generate(self, prompt, *, role):
            if not during_start and prompt == "one":
                entered.set()
                assert release.wait(timeout=5)
            return prompt, 0

    dispatch = ControllerSamplerDispatcher(Sampler, worker_count=2, queue_capacity=1)
    if during_start:
        original_enter = dispatch._controller.__aenter__

        async def delayed_enter():
            entered.set()
            assert await asyncio.to_thread(release.wait, 5)
            return await original_enter()

        monkeypatch.setattr(dispatch._controller, "__aenter__", delayed_enter)
    else:
        dispatch.start()

    first = _in_thread(lambda: dispatch.sample_all([SamplerRequest("a", "one")]))
    try:
        assert entered.wait(timeout=5)
        second = _in_thread(lambda: dispatch.sample_all([SamplerRequest("b", "two")]))
        with pytest.raises(RuntimeError, match="already active"):
            second.result(timeout=2)
        assert not first.done()
    finally:
        release.set()

    assert [item.request.request_id for item in first.result(timeout=5)] == ["a"]
    with dispatch:
        assert dispatch.sample_all([SamplerRequest("b", "two")])[0].sequence == 1
    assert dispatch.controller_report()["validation"]["ok"]


@pytest.mark.parametrize("failure", ["set_event_loop", "run_forever"])
def test_loop_failure_before_first_callback_wakes_caller(monkeypatch, failure):
    import asyncio

    dispatch = ControllerSamplerDispatcher(
        lambda: FakeSampler(0, None, None), worker_count=1, queue_capacity=1
    )
    loop = asyncio.new_event_loop()
    monkeypatch.setattr(asyncio, "new_event_loop", lambda: loop)

    def fail(*args):
        raise RuntimeError("loop startup failed")

    if failure == "set_event_loop":
        monkeypatch.setattr(asyncio, failure, fail)
    else:
        monkeypatch.setattr(loop, failure, fail)
    with pytest.raises(RuntimeError, match="loop startup failed"):
        _in_thread(dispatch.start).result(timeout=5)
    assert loop.is_closed()
    assert not dispatch._thread.is_alive()
    with pytest.raises(RuntimeError, match="closed"):
        dispatch.start()


@pytest.mark.parametrize("reward", [False, True])
@pytest.mark.parametrize("cancelled", [False, True])
def test_backend_future_cancellation_and_iterator_exhaustion(monkeypatch, reward, cancelled):
    from concurrent.futures import CancelledError

    sampler = FakeSampler(0, None, None)
    dispatch = ControllerSamplerDispatcher(lambda: sampler, worker_count=1, queue_capacity=1)
    future = Future()
    future.cancel()
    errors = []

    def fail(*args, **kwargs):
        try:
            if cancelled:
                future.result()
            next(iter(()))
        except (CancelledError, StopIteration) as exc:
            errors.append(exc)
            raise

    request = SamplerRequest("a", "prompt", max_attempts=3 if cancelled else 1)
    if reward:
        outcome, = dispatch.sample_all([request])
        monkeypatch.setattr(sampler, "record_reward", fail)
        result = _in_thread(lambda: dispatch.record_reward(outcome.task_id, 1))
    else:
        monkeypatch.setattr(sampler, "generate", fail)
        result = _in_thread(lambda: dispatch.sample_all([request]))

    if cancelled:
        with pytest.raises(CancelledError) as caught:
            result.result(timeout=5)
        assert caught.value is errors[0]
    else:
        if reward:
            with pytest.raises(RuntimeError) as caught:
                result.result(timeout=5)
            error = caught.value
        else:
            outcome, = result.result(timeout=5)
            error = outcome.error
        assert isinstance(error, RuntimeError)
        assert error.__cause__ is errors[0]
    assert len(errors) == 1
    report = _in_thread(dispatch.close).result(timeout=5)
    assert report["validation"]["ok"]
    assert report["reward_count"] == 0
    assert dispatch._loop.is_closed()
    assert not dispatch._thread.is_alive()


@pytest.mark.parametrize("reward", [False, True])
def test_close_between_start_and_submission(monkeypatch, reward):
    dispatch = ControllerSamplerDispatcher(
        lambda: FakeSampler(0, None, None), worker_count=1, queue_capacity=1
    )
    paused = threading.Event()
    resume = threading.Event()

    def pause():
        paused.set()
        assert resume.wait(timeout=5)

    def requests():
        pause()
        yield SamplerRequest("a", "prompt")

    if reward:
        outcome, = dispatch.sample_all([SamplerRequest("a", "prompt")])
        start = dispatch.start

        def delayed_start():
            start()
            pause()

        monkeypatch.setattr(dispatch, "start", delayed_start)
        caller = _in_thread(lambda: dispatch.record_reward(outcome.task_id, 1))
    else:
        caller = _in_thread(lambda: dispatch.sample_all(requests()))

    assert paused.wait(timeout=5)
    close_loop = dispatch._loop.close
    close_dispatch = dispatch.close
    rejected = threading.Event()

    def cleanup(**kwargs):
        # The caller reached _operation's error handler before loop.close.
        rejected.set()
        return close_dispatch(**kwargs)

    def delayed_loop_close():
        # run_forever has returned, but the loop still accepts callbacks.
        resume.set()
        rejected.wait(timeout=5)
        close_loop()

    monkeypatch.setattr(dispatch, "close", cleanup)
    monkeypatch.setattr(dispatch._loop, "close", delayed_loop_close)
    report = _in_thread(close_dispatch).result(timeout=10)
    assert rejected.is_set()
    with pytest.raises(RuntimeError, match="sampler dispatcher is closed"):
        caller.result(timeout=5)
    assert report["submitted_count"] == int(reward)
    assert report["reward_count"] == 0


@pytest.mark.parametrize("lookup", [True, False])
def test_generate_lookup_or_result_cancellation_closes_loop(lookup):
    cancellation = asyncio.CancelledError("generation")

    class Result(tuple):
        def __len__(self):
            raise cancellation

    class Sampler:
        validated = False

        @property
        def generate(self):
            if lookup and self.validated:
                raise cancellation
            self.validated = True
            return lambda prompt, *, role: Result((prompt, 0))

    dispatch = ControllerSamplerDispatcher(Sampler, worker_count=1, queue_capacity=1)
    with pytest.raises(asyncio.CancelledError) as caught:
        _in_thread(lambda: dispatch.sample_all([SamplerRequest("a", "prompt")])).result(timeout=5)
    assert caught.value is cancellation
    assert dispatch._loop.is_closed()
    assert not dispatch._thread.is_alive()


@pytest.mark.parametrize("lookup", [True, False])
def test_reward_iterator_exhaustion_closes_loop(lookup):
    from collections.abc import Mapping

    failure = StopIteration("empty")

    class Event(Mapping):
        def __iter__(self):
            return iter(["reward"])

        def __len__(self):
            return 1

        def __getitem__(self, key):
            raise failure

    class Sampler(FakeSampler):
        @property
        def record_reward(self):
            if lookup:
                raise failure
            return lambda *args: Event()

    dispatch = ControllerSamplerDispatcher(
        lambda: Sampler(0, None, None), worker_count=1, queue_capacity=1
    )
    outcome, = dispatch.sample_all([SamplerRequest("a", "prompt")])
    with pytest.raises(RuntimeError) as caught:
        _in_thread(lambda: dispatch.record_reward(outcome.task_id, 1)).result(timeout=5)
    assert caught.value.__cause__ is failure
    assert dispatch._loop.is_closed()
    assert not dispatch._thread.is_alive()


def test_history_property_can_read_report_and_reject_blocking_calls():
    reports = []

    class Sampler:
        @property
        def call_history(self):
            reports.append(dispatch.controller_report())
            with pytest.raises(RuntimeError):
                dispatch.record_reward("a", 1)
            with pytest.raises(RuntimeError):
                dispatch.close()
            return []

        def generate(self, prompt, *, role):
            return prompt, 0

    dispatch = ControllerSamplerDispatcher(Sampler, worker_count=1, queue_capacity=1)
    outcome, = _in_thread(lambda: dispatch.sample_all([SamplerRequest("a", "one")])).result(timeout=5)
    assert outcome.error is None
    assert reports[0]["submitted_count"] == 1
    assert _in_thread(dispatch.close).result(timeout=5)["validation"]["ok"]


@pytest.mark.parametrize("nested_reward", [True, False])
def test_backend_rejects_nested_submission(nested_reward):
    rejected = []

    def submit():
        try:
            if nested_reward:
                dispatch.record_reward(first.task_id, 1)
            else:
                dispatch.sample_all([SamplerRequest("nested", "nested")])
        except RuntimeError as exc:
            rejected.append(exc)

    class Sampler(FakeSampler):
        def generate(self, prompt, *, role):
            if prompt == "two":
                submit()
            return super().generate(prompt, role=role)

        def record_reward(self, *args):
            if not nested_reward:
                submit()
            return super().record_reward(*args)

    dispatch = ControllerSamplerDispatcher(
        lambda: Sampler(0, None, None), worker_count=1, queue_capacity=1
    )
    first, = dispatch.sample_all([SamplerRequest("a", "one")])
    if nested_reward:
        second, = _in_thread(lambda: dispatch.sample_all([SamplerRequest("b", "two")])).result(timeout=5)
        assert second.error is None
    _in_thread(lambda: dispatch.record_reward(first.task_id, 1)).result(timeout=5)
    assert len(rejected) == 1
    assert _in_thread(dispatch.close).result(timeout=5)["validation"]["ok"]


@pytest.mark.parametrize("cancel_first", [False, True])
def test_final_history_cancellation_priority(cancel_first):
    first = (asyncio.CancelledError if cancel_first else OSError)("generation")
    last = asyncio.CancelledError("history")

    class Sampler:
        attempted = False

        @property
        def call_history(self):
            if self.attempted:
                raise last
            return []

        def generate(self, prompt, *, role):
            self.attempted = True
            raise first

    dispatch = ControllerSamplerDispatcher(Sampler, worker_count=1, queue_capacity=1)
    with pytest.raises(asyncio.CancelledError) as caught:
        _in_thread(lambda: dispatch.sample_all([SamplerRequest("a", "prompt")])).result(timeout=5)
    assert caught.value is (first if cancel_first else last)
    assert dispatch._loop.is_closed()
    assert not dispatch._thread.is_alive()


def _wait_for_count(dispatch, key, count):
    async def wait():
        controller = dispatch._controller
        async with asyncio.timeout(5), controller._condition:
            await controller._condition.wait_for(lambda: controller.snapshot()[key] >= count)

    dispatch._call(wait)


@pytest.mark.parametrize("accepted", [1, 2], ids=["backlog", "queue"])
@pytest.mark.parametrize("more", [False, True])
def test_close_at_capacity_drains_accepted_requests(monkeypatch, accepted, more):
    started = threading.Event()
    release = threading.Event()
    closing = threading.Event()

    class Sampler:
        def generate(self, prompt, *, role):
            started.set()
            assert release.wait(timeout=5)
            return prompt, 0

    dispatch = ControllerSamplerDispatcher(
        Sampler, worker_count=1, queue_capacity=1, max_backlog=1 if accepted == 1 else 4
    )
    original_close = dispatch._controller.aclose

    async def signal_close(**kwargs):
        closing.set()
        return await original_close(**kwargs)

    monkeypatch.setattr(dispatch._controller, "aclose", signal_close)
    requests = [SamplerRequest(str(i), str(i)) for i in range(accepted + more)]
    batch = _in_thread(lambda: dispatch.sample_all(requests))
    try:
        assert started.wait(timeout=5)
        _wait_for_count(dispatch, "submitted_count", accepted)
        closed = _in_thread(dispatch.close)
        assert closing.wait(timeout=5)
    finally:
        release.set()
    report = closed.result(timeout=5)
    if more:
        with pytest.raises(RuntimeError, match="sampler dispatcher is closed"):
            batch.result(timeout=5)
    else:
        assert [o.request for o in batch.result(timeout=5)] == requests
    assert report["submitted_count"] == report["merge_count"] == accepted
    assert report["validation"]["ok"]


@pytest.mark.parametrize("limit", [1, 2])
def test_ready_cancellation_precedes_next_submission(limit):
    cancellation = asyncio.CancelledError("backend cancelled")
    calls = []

    class Sampler:
        def generate(self, prompt, *, role):
            calls.append(prompt)
            raise cancellation

    dispatch = ControllerSamplerDispatcher(
        Sampler, worker_count=1, queue_capacity=2, max_calls_by_role={"mutation": limit}
    )

    def requests():
        yield SamplerRequest("a", "one")
        _wait_for_count(dispatch, "finished_count", 1)
        yield SamplerRequest("b", "two")

    with pytest.raises(asyncio.CancelledError) as caught:
        _in_thread(lambda: dispatch.sample_all(requests())).result(timeout=5)
    assert caught.value is cancellation
    assert calls == ["one"]
    report = dispatch.controller_report()
    assert report["submitted_count"] == report["merge_count"] == 1
    assert report["validation"]["ok"]


@pytest.mark.parametrize(("prefix", "close"), [(0, False), (1, False), (0, True)])
def test_ready_cancellation_precedes_iteration_error(prefix, close):
    pulling = threading.Event()
    cancellation = asyncio.CancelledError("backend cancelled")

    class Sampler:
        def generate(self, prompt, *, role):
            if prompt == "cancel":
                assert pulling.wait(timeout=5)
                raise cancellation
            return prompt, 0

    dispatch = ControllerSamplerDispatcher(Sampler, worker_count=1, queue_capacity=3)

    def requests():
        if prefix:
            yield SamplerRequest("a", "success")
        yield SamplerRequest("b", "cancel")
        pulling.set()
        _wait_for_count(dispatch, "finished_count", prefix + 1)
        if close:
            dispatch.close()
        raise ValueError("iteration failed")

    with pytest.raises(asyncio.CancelledError) as caught:
        _in_thread(lambda: dispatch.sample_all(requests())).result(timeout=5)
    assert caught.value is cancellation
    report = dispatch.controller_report()
    assert report["submitted_count"] == report["merge_count"] == prefix + 1
    assert report["validation"]["ok"]
    assert dispatch._loop.is_closed()
    assert not dispatch._thread.is_alive()


def test_ready_cancellation_after_success_stops_next_pull():
    cancellation = asyncio.CancelledError("second cancelled")
    release = threading.Event()
    started = threading.Event()

    class Sampler:
        def generate(self, prompt, *, role):
            if prompt == "one":
                started.set()
                assert release.wait(timeout=5)
                return prompt, 0
            raise cancellation

    dispatch = ControllerSamplerDispatcher(
        Sampler, worker_count=2, queue_capacity=2, max_backlog=2
    )

    def requests():
        yield SamplerRequest("a", "one")
        yield SamplerRequest("b", "two")
        pytest.fail("pulled past a ready cancellation")

    batch = _in_thread(lambda: dispatch.sample_all(requests()))
    try:
        assert started.wait(timeout=5)
        _wait_for_count(dispatch, "finished_count", 1)
    finally:
        release.set()
    with pytest.raises(asyncio.CancelledError) as caught:
        batch.result(timeout=5)
    assert caught.value is cancellation
    assert dispatch.controller_report()["merge_count"] == 2


@pytest.mark.parametrize("prefix", [False, True])
def test_ordered_cancellation_stops_queue_during_pull(prefix):
    pulling = threading.Event()
    release_first = threading.Event()
    cancellation = asyncio.CancelledError("backend cancelled")
    calls = []

    class Sampler:
        def generate(self, prompt, *, role):
            calls.append(prompt)
            if prompt == "prefix":
                assert release_first.wait(timeout=5)
            if prompt == "cancel":
                assert pulling.wait(timeout=5)
                raise cancellation
            return prompt, 0

    dispatch = ControllerSamplerDispatcher(
        Sampler, worker_count=2 if prefix else 1, queue_capacity=4
    )

    def requests():
        if prefix:
            yield SamplerRequest("0", "prefix")
        yield SamplerRequest("1", "cancel")
        yield SamplerRequest("2", "queued")
        if not prefix:
            yield SamplerRequest("3", "queued")
        pulling.set()
        _wait_for_count(dispatch, "finished_count", 1)
        release_first.set()
        _wait_for_count(dispatch, "finished_count", 3)

    with pytest.raises(asyncio.CancelledError) as caught:
        dispatch.sample_all(requests())
    assert caught.value is cancellation
    assert "queued" not in calls
    report = dispatch.controller_report()
    assert report["status_counts"]["cancelled"] == (1 if prefix else 2)
    assert report["validation"]["ok"]


def test_dispatcher_closes_retained_iterator_on_rejection():
    closed = []

    def requests():
        try:
            yield SamplerRequest("a", "one")
            yield SamplerRequest("a", "two")
        finally:
            closed.append(threading.get_ident())

    source = requests()
    dispatch = ControllerSamplerDispatcher(
        lambda: FakeSampler(0, None, None), worker_count=1, queue_capacity=2
    )
    with pytest.raises(ValueError, match="duplicate"):
        dispatch.sample_all(source)
    assert closed == [threading.get_ident()]


@pytest.mark.parametrize(
    ("rejected", "error", "message"),
    [
        (SamplerRequest("a", "duplicate"), ValueError, "duplicate request_id"),
        (SamplerRequest("c", "over budget"), RuntimeError, "budget exhausted"),
        (None, ValueError, "request must be a SamplerRequest"),
        (asyncio.CancelledError("cancelled"), asyncio.CancelledError, "cancelled"),
        (KeyboardInterrupt("interrupted"), KeyboardInterrupt, "interrupted"),
        (SystemExit("exiting"), SystemExit, "exiting"),
        (GeneratorExit("source exited"), GeneratorExit, "source exited"),
    ],
)
def test_rejection_cancels_queue_before_iterator_cleanup(rejected, error, message):
    started = threading.Event()
    release = threading.Event()
    calls = []
    cleanup = []

    class Sampler:
        def generate(self, prompt, *, role):
            calls.append(prompt)
            started.set()
            assert release.wait(timeout=5)
            return prompt, 0

    dispatch = ControllerSamplerDispatcher(
        Sampler, worker_count=1, queue_capacity=3, max_calls_by_role={"mutation": 2}
    )

    def requests():
        yield SamplerRequest("a", "running")
        assert started.wait(timeout=5)
        yield SamplerRequest("b", "queued")
        if isinstance(rejected, BaseException):
            raise rejected
        yield rejected

    class Source:
        def __init__(self):
            self.items = requests()

        def __iter__(self):
            return self

        def __next__(self):
            return next(self.items)

        def close(self):
            # Let the worker finish before dispatcher shutdown can cancel anything.
            release.set()
            _wait_for_count(dispatch, "finished_count", 2)
            cleanup.append(threading.get_ident())

    with pytest.raises(error, match=message) as caught:
        dispatch.sample_all(Source())
    if isinstance(rejected, BaseException):
        assert caught.value is rejected
    assert cleanup == [threading.get_ident()]
    assert calls == ["running"]
    report = dispatch.controller_report()
    assert report["status_counts"]["cancelled"] == 1
    assert report["status_counts"]["succeeded"] == 1
    assert report["validation"]["ok"]
