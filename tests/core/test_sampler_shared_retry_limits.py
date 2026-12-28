"""Offline contention checks for shared sampler retry reservations."""

import asyncio
import threading

import pytest

from libreevolve.core.async_sampler import (
    STATUS_FAILED,
    STATUS_SUCCEEDED,
    TERMINATION_ROLE_BUDGET_EXHAUSTED,
    AsyncLLMSamplerController,
    SamplerRequest,
)

WAIT = 5.0


class FailingLLM:
    def __init__(self, release):
        self.started = threading.Event()
        self.release = release
        self.calls = []

    def generate(self, prompt, role="mutation"):
        self.calls.append((prompt, role))
        if prompt == "unrelated":
            return "ok", 0
        self.started.set()
        if not self.release.wait(WAIT):
            raise AssertionError("initial attempts were not released")
        raise RuntimeError("provider failure")


def test_two_workers_compete_for_one_wildcard_retry():
    async def scenario():
        release = threading.Event()
        llms = [FailingLLM(release), FailingLLM(release)]
        controller = AsyncLLMSamplerController(
            llms, queue_capacity=4, max_calls_by_role={"eval:*": 3, "eval:one": 2, "summary": 2}
        )
        async with controller:
            try:
                for index, role in enumerate(("eval:one", "eval:two")):
                    await controller.submit(
                        SamplerRequest(str(index), f"p{index}", role=role, max_attempts=3)
                    )
                for llm in llms:
                    assert await asyncio.to_thread(llm.started.wait, WAIT)
                assert controller.remaining_role_call_capacity("eval:one") == 1
                assert controller.remaining_role_call_capacity("eval:two") == 1
                release.set()
                outcomes = []
                while len(outcomes) < 2:
                    outcomes.extend(await asyncio.wait_for(controller.collect(wait=True), WAIT))
                assert controller.remaining_role_call_capacity("eval:one") == 0
                assert controller.remaining_role_call_capacity("eval:two") == 0
                before = controller.snapshot()
                with pytest.raises(RuntimeError, match="budget exhausted before eval:three"):
                    await controller.submit(SamplerRequest("denied", "denied", role="eval:three"))
                assert controller.snapshot()["role_call_limits"] == before["role_call_limits"]
                assert controller.snapshot()["submitted_count"] == 2
                assert controller.remaining_role_call_capacity("summary") == 2
                assert controller.remaining_role_call_capacity("other") is None
                await controller.submit(SamplerRequest("unrelated", "unrelated", role="summary"))
                outcomes.extend(await asyncio.wait_for(controller.collect(wait=True), WAIT))
                assert controller.remaining_role_call_capacity("summary") == 1
            finally:
                release.set()
        return controller.snapshot(), outcomes, llms

    report, outcomes, llms = asyncio.run(scenario())
    assert [outcome.sequence for outcome in outcomes] == [0, 1, 2]
    assert [outcome.merge_order for outcome in outcomes] == [0, 1, 2]
    assert [outcome.status for outcome in outcomes] == [STATUS_FAILED, STATUS_FAILED, STATUS_SUCCEEDED]
    assert [outcome.execution["termination_reason"] for outcome in outcomes[:2]] == [
        TERMINATION_ROLE_BUDGET_EXHAUSTED, TERMINATION_ROLE_BUDGET_EXHAUSTED
    ]
    counts = [outcome.execution["attempt_count"] for outcome in outcomes[:2]]
    assert sorted(counts) == [1, 2]
    assert all(isinstance(outcome.error, RuntimeError) for outcome in outcomes[:2])
    assert [len(llm.calls) for llm in llms] == [counts[0] + 1, counts[1]]
    assert sum(len(llm.calls) for llm in llms) == 4
    assert report["attempts"]["provider_attempt_count"] == 4
    assert report["attempts"]["retry_count"] == 1
    assert report["role_call_limits"]["reserved_calls_by_role"] == {
        "eval:one": counts[0], "eval:two": counts[1], "summary": 1
    }
    assert report["termination_counts"][TERMINATION_ROLE_BUDGET_EXHAUSTED] == 2
    assert report["validation"]["ok"] is True


def test_exact_limit_exhausts_before_wildcard_and_other_roles_can_run():
    async def scenario():
        release = threading.Event()
        release.set()
        llms = [FailingLLM(release), FailingLLM(release)]
        async with AsyncLLMSamplerController(
            llms, queue_capacity=2, max_calls_by_role={"eval:*": 3, "eval:one": 1}
        ) as controller:
            await controller.submit(SamplerRequest("one", "p0", role="eval:one", max_attempts=2))
            first = await asyncio.wait_for(controller.collect(wait=True), WAIT)
            assert controller.remaining_role_call_capacity("eval:one") == 0
            assert controller.remaining_role_call_capacity("eval:two") == 2
            with pytest.raises(RuntimeError, match="budget exhausted before eval:one"):
                await controller.submit(SamplerRequest("denied", "denied", role="eval:one"))
            await controller.submit(SamplerRequest("two", "unrelated", role="eval:two"))
            second = await asyncio.wait_for(controller.collect(wait=True), WAIT)
        return controller.snapshot(), first + second, llms

    report, outcomes, llms = asyncio.run(scenario())
    assert [outcome.status for outcome in outcomes] == [STATUS_FAILED, STATUS_SUCCEEDED]
    assert outcomes[0].execution["termination_reason"] == TERMINATION_ROLE_BUDGET_EXHAUSTED
    assert outcomes[0].execution["attempt_count"] == 1
    assert sum(len(llm.calls) for llm in llms) == 2
    assert report["attempts"]["retry_count"] == 0
    assert report["role_call_limits"]["reserved_calls_by_role"] == {"eval:one": 1, "eval:two": 1}
    assert report["validation"]["ok"] is True
