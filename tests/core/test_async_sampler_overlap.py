"""Offline tests for overlap, ordered merge and per-request budgets (#277).

Fake samplers stand in for providers. Ordering is forced with threading events
that have bounded timeouts, and time comes from injected clocks (a counter or a
manually advanced clock). No test sleeps for timing or makes network or model
calls.
"""

from __future__ import annotations

import asyncio
import itertools
import json
import threading
from pathlib import Path

import pytest

from libreevolve.core.async_sampler import (
    MAX_ASYNC_LLM_ATTEMPTS,
    STATUS_CANCELLED,
    STATUS_FAILED,
    STATUS_SUCCEEDED,
    TERMINATION_ATTEMPTS_EXHAUSTED,
    TERMINATION_CANCELLED_BEFORE_START,
    TERMINATION_CANCELLED_BETWEEN_ATTEMPTS,
    TERMINATION_COMPLETED,
    TERMINATION_DEADLINE_EXCEEDED,
    TERMINATION_QUEUE_WAIT_EXCEEDED,
    TERMINATION_ROLE_BUDGET_EXHAUSTED,
    AsyncLLMSamplerController,
    AsyncOutcomeOrderError,
    SamplerDeadlineExceeded,
    SamplerQueueWaitExceeded,
    SamplerRequest,
    validate_async_sampler_report,
)

WAIT = 5.0


class CounterClock:
    """Thread-safe monotonic counter: every reading is strictly larger."""

    def __init__(self) -> None:
        self._counter = itertools.count()
        self._lock = threading.Lock()

    def __call__(self) -> float:
        with self._lock:
            return float(next(self._counter))


class ManualClock:
    """A clock that only moves when a test or a fake provider advances it."""

    def __init__(self) -> None:
        self._now = 100.0
        self._lock = threading.Lock()

    def __call__(self) -> float:
        with self._lock:
            return self._now

    def advance(self, seconds: float) -> None:
        with self._lock:
            self._now += seconds


class ConcurrencyProbe:
    """Counts generate calls that are inside a provider at the same moment."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self.active = 0
        self.max_active = 0

    def enter(self) -> None:
        with self._lock:
            self.active += 1
            self.max_active = max(self.max_active, self.active)

    def leave(self) -> None:
        with self._lock:
            self.active -= 1


class GatedLLM:
    """A worker-owned fake provider with per-prompt gates and failure scripts."""

    def __init__(
        self,
        name: str,
        *,
        probe: ConcurrencyProbe | None = None,
        gates: dict[str, threading.Event] | None = None,
        failures: dict[str, int] | None = None,
        clock: ManualClock | None = None,
        advance_by: float = 0.0,
    ) -> None:
        self.name = name
        self.probe = probe
        self.gates = gates or {}
        self.failures = dict(failures or {})
        self.clock = clock
        self.advance_by = advance_by
        self.call_history: list[dict] = []
        self.calls: list[str] = []
        self.namespace: str | None = None
        self.backends = [object()]
        self._started: dict[str, threading.Event] = {}
        self._lock = threading.Lock()

    def set_call_id_namespace(self, namespace: str) -> None:
        self.namespace = namespace

    def started_event(self, prompt: str) -> threading.Event:
        with self._lock:
            return self._started.setdefault(prompt, threading.Event())

    def generate(self, prompt: str, role: str = "mutation") -> tuple[str, int]:
        if self.probe is not None:
            self.probe.enter()
        try:
            self.calls.append(prompt)
            self.started_event(prompt).set()
            gate = self.gates.get(prompt)
            if gate is not None:
                assert gate.wait(WAIT), f"gate for {prompt!r} was never opened"
            if self.clock is not None and self.advance_by:
                self.clock.advance(self.advance_by)
            attempt = len([call for call in self.calls if call == prompt])
            if self.failures.get(prompt, 0) >= attempt:
                self.call_history.append(
                    {"id": f"{self.namespace}:{prompt}:{attempt}", "status": "error"}
                )
                raise RuntimeError(f"transient failure {attempt} for {prompt}")
            self.call_history.append(
                {"id": f"{self.namespace}:{prompt}:{attempt}", "status": "ok", "role": role}
            )
            return f"{self.name}:{prompt}", 0
        finally:
            if self.probe is not None:
                self.probe.leave()


def _request(index: int, **budgets) -> SamplerRequest:
    return SamplerRequest(request_id=f"req-{index}", prompt=f"p{index}", **budgets)


async def _wait_started(llm: GatedLLM, prompt: str) -> None:
    assert await asyncio.to_thread(llm.started_event(prompt).wait, WAIT)


async def _collect_all(controller: AsyncLLMSamplerController, count: int) -> list:
    outcomes: list = []
    while len(outcomes) < count:
        outcomes.extend(await asyncio.wait_for(controller.collect(wait=True), WAIT))
    return outcomes


def _codes(report: dict) -> set[str]:
    return {item["code"] for item in validate_async_sampler_report(report)["issues"]}


# ------------------------------------------------------------ overlap and cap


def test_independent_prompts_overlap_up_to_the_worker_cap_and_no_further():
    async def scenario():
        probe = ConcurrencyProbe()
        gates = {f"p{index}": threading.Event() for index in range(6)}
        llms = [GatedLLM(f"w{index}", probe=probe, gates=gates) for index in range(3)]
        controller = AsyncLLMSamplerController(llms, queue_capacity=6, clock=CounterClock())
        async with controller:
            for index in range(6):
                await controller.submit(_request(index))
            # The first wave holds all three workers at once.
            for index in range(3):
                await _wait_started(llms[index], f"p{index}")
            assert probe.active == 3
            # The second wave is queued behind its worker, not started.
            assert not any(llms[i].started_event(f"p{i + 3}").is_set() for i in range(3))
            running = controller.snapshot()
            assert running["running_count"] == 3
            assert running["queue"]["queued_count"] == 3
            for index in range(6):
                gates[f"p{index}"].set()
            outcomes = await _collect_all(controller, 6)
        return controller.snapshot(), outcomes, probe

    report, outcomes, probe = asyncio.run(scenario())
    assert probe.max_active == 3
    assert [outcome.sequence for outcome in outcomes] == list(range(6))
    assert report["max_running_observed"] == 3
    assert report["interval_overlap"]["max_concurrency"] == 3
    verification = dict(report["overlap_verification"])
    # Completion order among released gates is up to the thread scheduler.
    assert 0 <= verification.pop("out_of_order_completion_count") <= 6
    assert verification == {
        "worker_cap": 3,
        "max_running_observed": 3,
        "interval_max_concurrency": 3,
        "overlap_observed": True,
        "within_worker_cap": True,
        "merged_in_submission_order": True,
    }
    assert report["validation"]["ok"] is True


def test_a_single_worker_never_overlaps_calls():
    async def scenario():
        probe = ConcurrencyProbe()
        llm = GatedLLM("solo", probe=probe)
        async with AsyncLLMSamplerController(
            [llm], queue_capacity=2, clock=CounterClock()
        ) as controller:
            outcomes = await controller.sample_all([_request(index) for index in range(4)])
        return controller.snapshot(), outcomes, probe

    report, outcomes, probe = asyncio.run(scenario())
    assert probe.max_active == 1
    assert [outcome.status for outcome in outcomes] == [STATUS_SUCCEEDED] * 4
    assert report["overlap_verification"]["overlap_observed"] is False
    assert report["overlap_verification"]["within_worker_cap"] is True
    assert report["interval_overlap"]["overlapping_pair_count"] == 0
    assert report["validation"]["ok"] is True


# ------------------------------------------------------------- ordered merge


def test_reverse_completions_merge_in_proposal_order_with_request_identity():
    async def scenario():
        gates = {f"p{index}": threading.Event() for index in range(3)}
        llms = [GatedLLM(f"w{index}", gates=gates) for index in range(3)]
        requests = [_request(index) for index in range(3)]
        controller = AsyncLLMSamplerController(llms, queue_capacity=3, clock=CounterClock())
        async with controller:
            for request in requests:
                await controller.submit(request)
            for index in range(3):
                await _wait_started(llms[index], f"p{index}")
            # Finish in reverse; nothing is released until p0 finishes.
            for index, expected in ((2, [2]), (1, [2, 1])):
                gates[f"p{index}"].set()
                while controller.snapshot()["completion_order"] != expected:
                    await asyncio.sleep(0)
                assert await controller.collect() == []
            gates["p0"].set()
            outcomes = await _collect_all(controller, 3)
        return controller.snapshot(), outcomes, requests

    report, outcomes, requests = asyncio.run(scenario())
    assert report["completion_order"] == [2, 1, 0]
    assert [outcome.sequence for outcome in outcomes] == [0, 1, 2]
    assert [outcome.merge_order for outcome in outcomes] == [0, 1, 2]
    for outcome, request in zip(outcomes, requests):
        assert outcome.request is request
        assert outcome.execution["request_id"] == request.request_id
        assert outcome.response == f"w{outcome.sequence}:{request.prompt}"
    assert [row["request_id"] for row in report["merge_records"]] == [
        "req-0",
        "req-1",
        "req-2",
    ]
    assert report["overlap_verification"]["out_of_order_completion_count"] == 2
    assert report["overlap_verification"]["merged_in_submission_order"] is True
    assert report["validation"]["ok"] is True


def test_merge_rejects_an_outcome_that_lost_its_request_identity():
    async def scenario():
        gate = threading.Event()
        llm = GatedLLM("solo", gates={"p0": gate})
        controller = AsyncLLMSamplerController([llm], queue_capacity=2, clock=CounterClock())
        async with controller:
            await controller.submit(_request(0))
            await _wait_started(llm, "p0")
            gate.set()
            while controller.snapshot()["finished_count"] != 1:
                await asyncio.sleep(0)
            job = controller._jobs[0]
            stranger = SamplerRequest(request_id="req-x", prompt="p0")
            job.outcome = type(job.outcome)(
                **{**job.outcome.__dict__, "request": stranger}
            )
            with pytest.raises(AsyncOutcomeOrderError, match="merge position 0"):
                await controller.collect()
            # Discard the corrupted job so close can drain.
            del controller._jobs[0]
            controller._next_merge = 1

    asyncio.run(scenario())


# ------------------------------------------------------ per-request budgets


def test_retries_are_per_request_and_do_not_mutate_the_llm():
    async def scenario():
        llm = GatedLLM("solo", failures={"p0": 2})
        before = set(vars(llm))
        async with AsyncLLMSamplerController(
            [llm], queue_capacity=2, clock=CounterClock()
        ) as controller:
            outcomes = await controller.sample_all(
                [_request(0, max_attempts=3), _request(1)]
            )
        return controller.snapshot(), outcomes, llm, before

    report, outcomes, llm, before = asyncio.run(scenario())
    assert set(vars(llm)) == before
    first, second = outcomes
    assert first.status == STATUS_SUCCEEDED
    assert first.response == "solo:p0"
    assert first.execution["attempt_count"] == 3
    assert [row["error_type"] for row in first.execution["attempts"]] == [
        "RuntimeError",
        "RuntimeError",
        None,
    ]
    assert first.execution["termination_reason"] == TERMINATION_COMPLETED
    assert len(first.call_records) == 3
    assert first.mutation_call["status"] == "ok"
    assert second.execution["attempt_count"] == 1
    assert llm.calls == ["p0", "p0", "p0", "p1"]
    assert report["attempts"] == {
        "provider_attempt_count": 4,
        "retry_count": 2,
        "budget_owner": "sampler_request",
        "llm_attributes_mutated": False,
    }
    assert report["role_call_limits"]["reserved_calls_by_role"] == {"mutation": 4}
    assert report["validation"]["ok"] is True


def test_attempts_exhausted_returns_the_last_provider_error():
    async def scenario():
        llm = GatedLLM("solo", failures={"p0": 9})
        async with AsyncLLMSamplerController([llm], queue_capacity=1) as controller:
            outcomes = await controller.sample_all([_request(0, max_attempts=2)])
        return controller.snapshot(), outcomes

    report, (outcome,) = asyncio.run(scenario())
    assert outcome.status == STATUS_FAILED
    assert isinstance(outcome.error, RuntimeError)
    assert "transient failure 2" in str(outcome.error)
    assert outcome.execution["termination_reason"] == TERMINATION_ATTEMPTS_EXHAUSTED
    assert report["termination_counts"] == {TERMINATION_ATTEMPTS_EXHAUSTED: 1}
    assert report["validation"]["ok"] is True


def test_retries_reserve_role_calls_and_stop_at_the_global_limit():
    async def scenario():
        llm = GatedLLM("solo", failures={"p0": 9})
        async with AsyncLLMSamplerController(
            [llm], queue_capacity=1, max_calls_by_role={"mutation": 2}
        ) as controller:
            outcomes = await controller.sample_all([_request(0, max_attempts=5)])
            remaining = controller.remaining_role_call_capacity("mutation")
        return controller.snapshot(), outcomes, llm, remaining

    report, (outcome,), llm, remaining = asyncio.run(scenario())
    assert llm.calls == ["p0", "p0"]
    assert remaining == 0
    assert outcome.execution["termination_reason"] == TERMINATION_ROLE_BUDGET_EXHAUSTED
    assert outcome.execution["attempt_count"] == 2
    assert report["role_call_limits"]["reserved_calls_by_role"] == {"mutation": 2}


def test_a_late_response_is_discarded_after_its_deadline():
    async def scenario():
        clock = ManualClock()
        llm = GatedLLM("solo", clock=clock, advance_by=10.0)
        async with AsyncLLMSamplerController(
            [llm], queue_capacity=1, clock=clock
        ) as controller:
            outcomes = await controller.sample_all([_request(0, deadline_sec=5.0)])
        return controller.snapshot(), outcomes

    report, (outcome,) = asyncio.run(scenario())
    assert outcome.status == STATUS_FAILED
    assert outcome.response is None
    assert isinstance(outcome.error, SamplerDeadlineExceeded)
    assert outcome.execution["termination_reason"] == TERMINATION_DEADLINE_EXCEEDED
    # The paid call is still on the ledger.
    assert len(outcome.call_records) == 1
    assert outcome.execution["budgets"]["deadline_sec"] == 5.0
    assert report["validation"]["ok"] is True


def test_deadline_stops_retries_before_the_next_attempt():
    async def scenario():
        clock = ManualClock()
        llm = GatedLLM("solo", failures={"p0": 9}, clock=clock, advance_by=5.0)
        async with AsyncLLMSamplerController(
            [llm], queue_capacity=1, clock=clock
        ) as controller:
            outcomes = await controller.sample_all(
                [_request(0, max_attempts=4, deadline_sec=5.0)]
            )
        return outcomes, llm

    (outcome,), llm = asyncio.run(scenario())
    assert llm.calls == ["p0"]
    assert isinstance(outcome.error, SamplerDeadlineExceeded)
    assert isinstance(outcome.error.__cause__, RuntimeError)
    assert outcome.execution["attempt_count"] == 1
    assert outcome.execution["termination_reason"] == TERMINATION_DEADLINE_EXCEEDED


def test_queue_wait_budget_fails_a_request_without_a_provider_call():
    async def scenario():
        clock = ManualClock()
        gate = threading.Event()
        llm = GatedLLM("solo", gates={"p0": gate})
        async with AsyncLLMSamplerController(
            [llm], queue_capacity=2, clock=clock
        ) as controller:
            await controller.submit(_request(0))
            await controller.submit(_request(1, max_queue_wait_sec=2.0))
            await controller.submit(_request(2, max_queue_wait_sec=50.0))
            await _wait_started(llm, "p0")
            clock.advance(3.0)
            gate.set()
            outcomes = await _collect_all(controller, 3)
        return controller.snapshot(), outcomes, llm

    report, outcomes, llm = asyncio.run(scenario())
    assert llm.calls == ["p0", "p2"]
    expired = outcomes[1]
    assert expired.status == STATUS_FAILED
    assert isinstance(expired.error, SamplerQueueWaitExceeded)
    assert expired.execution["termination_reason"] == TERMINATION_QUEUE_WAIT_EXCEEDED
    assert expired.execution["attempt_count"] == 0
    assert expired.execution["queue_wait_sec"] == pytest.approx(3.0)
    assert expired.execution["started_monotonic_sec"] is None
    assert outcomes[2].status == STATUS_SUCCEEDED
    assert report["queue"]["queued_count"] == 0
    assert report["worker_records"][0]["failed_count"] == 1
    assert report["validation"]["ok"] is True


def test_cancel_pending_close_stops_retries_between_attempts():
    async def scenario():
        gate = threading.Event()
        llm = GatedLLM("solo", gates={"p0": gate}, failures={"p0": 9})
        controller = AsyncLLMSamplerController([llm], queue_capacity=2, clock=CounterClock())
        await controller.start()
        await controller.submit(_request(0, max_attempts=5))
        await controller.submit(_request(1))
        await _wait_started(llm, "p0")
        closing = asyncio.create_task(controller.aclose(cancel_pending=True))
        while not controller._cancel_pending:
            await asyncio.sleep(0)
        gate.set()
        report = await asyncio.wait_for(closing, WAIT)
        outcomes = await controller.collect()
        return report, outcomes, llm

    report, outcomes, llm = asyncio.run(scenario())
    assert llm.calls == ["p0"]
    assert [outcome.status for outcome in outcomes] == [STATUS_FAILED, STATUS_CANCELLED]
    assert outcomes[0].execution["termination_reason"] == (
        TERMINATION_CANCELLED_BETWEEN_ATTEMPTS
    )
    assert outcomes[1].execution["termination_reason"] == TERMINATION_CANCELLED_BEFORE_START
    assert report["validation"]["ok"] is True


@pytest.mark.parametrize(
    ("budgets", "message"),
    [
        ({"max_attempts": 0}, "max_attempts"),
        ({"max_attempts": MAX_ASYNC_LLM_ATTEMPTS + 1}, "max_attempts"),
        ({"max_attempts": True}, "max_attempts"),
        ({"deadline_sec": 0}, "deadline_sec"),
        ({"deadline_sec": float("nan")}, "deadline_sec"),
        ({"max_queue_wait_sec": -1.0}, "max_queue_wait_sec"),
        ({"max_queue_wait_sec": "5"}, "max_queue_wait_sec"),
    ],
)
def test_request_budgets_are_validated(budgets, message):
    with pytest.raises(ValueError, match=message):
        _request(0, **budgets)


# --------------------------------------------------- saved execution records


def test_execution_records_are_saved_in_completion_order(tmp_path: Path):
    path = tmp_path / "sampler_executions.jsonl"

    def append_jsonl(record: dict) -> None:
        with path.open("a", encoding="utf-8", newline="\n") as handle:
            handle.write(json.dumps(record, sort_keys=True) + "\n")

    async def scenario():
        gates = {"p0": threading.Event()}
        llms = [GatedLLM("w0", gates=gates), GatedLLM("w1")]
        async with AsyncLLMSamplerController(
            llms,
            queue_capacity=3,
            clock=CounterClock(),
            execution_record_sink=append_jsonl,
        ) as controller:
            await controller.submit(_request(0))
            await controller.submit(_request(1))
            await _wait_started(llms[0], "p0")
            while controller.snapshot()["completion_order"] != [1]:
                await asyncio.sleep(0)
            gates["p0"].set()
            await _collect_all(controller, 2)
        return controller.snapshot()

    report = asyncio.run(scenario())
    rows = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]
    assert [row["request_id"] for row in rows] == ["req-1", "req-0"]
    assert [row["completion_order"] for row in rows] == [0, 1]
    assert all(row["schema"] == report["task_records"][0]["schema"] for row in rows)
    assert report["execution_record_sink"] == {
        "configured": True,
        "delivered_count": 2,
        "error": None,
    }
    assert report["validation"]["ok"] is True


def test_sink_receives_cancelled_records_and_copies():
    saved: list[dict] = []

    async def scenario():
        gate = threading.Event()
        llm = GatedLLM("solo", gates={"p0": gate})
        controller = AsyncLLMSamplerController(
            [llm], queue_capacity=2, clock=CounterClock(), execution_record_sink=saved.append
        )
        await controller.submit(_request(0))
        await controller.submit(_request(1))
        await _wait_started(llm, "p0")
        closing = asyncio.create_task(controller.aclose(cancel_pending=True))
        while not controller._cancel_pending:
            await asyncio.sleep(0)
        gate.set()
        return await asyncio.wait_for(closing, WAIT)

    report = asyncio.run(scenario())
    assert [(row["request_id"], row["status"]) for row in saved] == [
        ("req-1", STATUS_CANCELLED),
        ("req-0", STATUS_SUCCEEDED),
    ]
    saved[0]["status"] = "tampered"
    assert report["task_records"][1]["status"] == STATUS_CANCELLED
    assert report["validation"]["ok"] is True


def test_a_failing_sink_is_reported_and_sampling_continues():
    calls: list[str] = []

    def broken_sink(record: dict) -> None:
        calls.append(record["request_id"])
        raise OSError("disk full")

    async def scenario():
        async with AsyncLLMSamplerController(
            [GatedLLM("solo")], queue_capacity=2, execution_record_sink=broken_sink
        ) as controller:
            outcomes = await controller.sample_all([_request(0), _request(1)])
        return controller.snapshot(), outcomes

    report, outcomes = asyncio.run(scenario())
    assert [outcome.status for outcome in outcomes] == [STATUS_SUCCEEDED] * 2
    assert calls == ["req-0"]
    assert report["execution_record_sink"] == {
        "configured": True,
        "delivered_count": 0,
        "error": "OSError: disk full",
    }
    assert "execution_records_not_saved" in _codes(report)


def test_sink_must_be_callable():
    with pytest.raises(ValueError, match="execution_record_sink"):
        AsyncLLMSamplerController(
            [GatedLLM("solo")], queue_capacity=1, execution_record_sink="file.jsonl"
        )


# ------------------------------------------------------------------ validator


def test_validator_flags_identity_budget_and_overlap_drift():
    async def scenario():
        async with AsyncLLMSamplerController(
            [GatedLLM("a"), GatedLLM("b")], queue_capacity=2, clock=CounterClock()
        ) as controller:
            await controller.sample_all([_request(0), _request(1)])
        return controller.snapshot()

    report = asyncio.run(scenario())
    assert report["validation"]["ok"] is True
    records = report["task_records"]
    verification = report["overlap_verification"]

    duplicated = [records[0], {**records[1], "request_id": records[0]["request_id"]}]
    assert "request_identity_drift" in _codes({**report, "task_records": duplicated})
    swapped = [dict(row) for row in report["merge_records"]]
    swapped[0]["request_id"] = "req-1"
    assert "request_identity_drift" in _codes({**report, "merge_records": swapped})
    over = [{**records[0], "attempt_count": 2}, records[1]]
    assert "attempt_budget_exceeded" in _codes({**report, "task_records": over})
    assert "worker_bound_exceeded" in _codes(
        {**report, "overlap_verification": {**verification, "within_worker_cap": False}}
    )
    assert "nondeterministic_merge_order" in _codes(
        {
            **report,
            "overlap_verification": {**verification, "merged_in_submission_order": False},
        }
    )
    assert "overlap_verification_drift" in _codes(
        {**report, "overlap_verification": {**verification, "interval_max_concurrency": 9}}
    )
    assert "llm_mutation_overclaim" in _codes(
        {**report, "attempts": {**report["attempts"], "llm_attributes_mutated": True}}
    )
    assert "execution_records_not_saved" in _codes(
        {
            **report,
            "execution_record_sink": {"configured": True, "delivered_count": 1, "error": None},
        }
    )
