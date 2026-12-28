import asyncio
from concurrent.futures import CancelledError
import logging
import threading

import pytest

from libreevolve.core.critique_pool import Reviewer, review_proposal
from libreevolve.core.diff import validate_diff_payload_shape
from libreevolve.llm.adapter_contract import (
    GenerationRequest, ProviderAdapterError, ProviderErrorKind, TextBackendAdapter, run_generation,
)
from libreevolve.llm.anthropic import AnthropicCancelledError
from libreevolve.llm.codex_cli import CodexCLIBackend, CodexCallCancelledError
from libreevolve.llm.live_cancellation import ProviderCallCancelled, ProviderCancelToken
from libreevolve.llm.ollama import OllamaCallCancelledError


def run(coro):
    return asyncio.run(coro)


def test_concurrent_first_valid_and_sanitized_outcomes():
    async def scenario():
        started = [asyncio.Event(), asyncio.Event()]
        release = [asyncio.Event(), asyncio.Event()]

        def reviewer(index, text):
            async def call(original):
                assert original == "original"
                started[index].set()
                await release[index].wait()
                return text
            return call

        task = asyncio.create_task(review_proposal(
            "original", [Reviewer("a", reviewer(0, "slow")), Reviewer("b", reviewer(1, "fast"))],
            lambda revision: True, policy="first_valid"))
        await asyncio.gather(*(event.wait() for event in started))
        release[1].set()
        await asyncio.sleep(0)
        release[0].set()
        result = await task
        assert result.proposal == "fast"
        assert result.selected_reviewers == ("b",)
        assert [o.status for o in result.outcomes] == ["accepted", "accepted"]
        assert all(o.latency_seconds >= 0 for o in result.outcomes)
        assert "slow" not in repr(result.outcomes) and "fast" not in repr(result.outcomes)
    run(scenario())


def test_consensus_tie_uses_reviewer_order_and_returns_all_supporters():
    async def call(text):
        return text
    result = run(review_proposal("original", [
        Reviewer("a", lambda _: call("x")), Reviewer("b", lambda _: call("y")),
        Reviewer("c", lambda _: call("y")), Reviewer("d", lambda _: call("x")),
    ], lambda _: True, policy="consensus"))
    assert result.proposal == "x"
    assert result.selected_reviewers == ("a", "d")


def test_best_ranked_tie_and_invalid_revision():
    valid = '<<<<<<< SEARCH\na\n=======\nb\n>>>>>>> REPLACE'
    async def call(text):
        return text
    result = run(review_proposal("original", [
        Reviewer("bad", lambda _: call("malformed diff")),
        Reviewer("a", lambda _: call(valid)), Reviewer("b", lambda _: call(valid + '\n')),
    ], lambda text: validate_diff_payload_shape(text) is None, policy="best_ranked",
        rankings={"bad": 99, "a": 1, "b": 1}))
    assert result.proposal == valid
    assert result.selected_reviewers == ("a",)
    assert [o.status for o in result.outcomes] == ["rejected", "accepted", "accepted"]


@pytest.mark.parametrize("grouped", [False, True])
@pytest.mark.parametrize("adapter", [False, True])
def test_failures_and_total_rejection_do_not_leak_details(grouped, adapter, caplog):
    caplog.set_level(logging.INFO, logger="libreevolve.core.critique_pool")
    def failure(exc):
        if adapter:
            exc = ProviderAdapterError(ProviderErrorKind.TIMEOUT, str(exc))
        return ExceptionGroup("sensitive group", [exc]) if grouped else exc


    async def broken(_):
        raise failure(RuntimeError("sensitive failure"))
    async def invalid(_):
        return "private revision"
    def validate(_):
        raise failure(ValueError("sensitive validation"))
    result = run(review_proposal("original", [Reviewer("a", broken), Reviewer("b", invalid)], validate))
    assert result.proposal == "original"
    assert result.selected_reviewers == ()
    assert [o.status for o in result.outcomes] == ["error", "rejected"]
    assert "sensitive" not in caplog.text and "private revision" not in caplog.text
    assert "sensitive" not in repr(result) and "private revision" not in repr(result)


def test_cancellation_propagates_and_cancels_reviewers():
    async def scenario():
        started = asyncio.Event()
        cancelled = asyncio.Event()
        async def reviewer(_):
            started.set()
            try:
                await asyncio.Event().wait()
            finally:
                cancelled.set()
        task = asyncio.create_task(review_proposal("original", [Reviewer("a", reviewer)], lambda _: True))
        await started.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert cancelled.is_set()
    run(scenario())


def test_configuration_rejected_before_callbacks():
    calls = []
    async def reviewer(_):
        calls.append(1)
        return "x"
    async def scenario():
        for reviewers, kwargs in [
            ([Reviewer("a", reviewer), Reviewer("a", reviewer)], {}),
            ([Reviewer(str(i), reviewer) for i in range(33)], {}),
            ([Reviewer("a", reviewer)], {"policy": "unknown"}),
            ([Reviewer("a", reviewer)], {"policy": "best_ranked", "rankings": {}}),
            ([Reviewer("a", reviewer)], {"policy": "best_ranked", "rankings": {"a": float("nan")}}),
        ]:
            with pytest.raises(ValueError):
                await review_proposal("original", reviewers, lambda _: True, **kwargs)
        assert not calls
    run(scenario())


@pytest.mark.parametrize("token", [
    pytest.param("ghp_" + "A" * 36, id="github"),
    pytest.param("reviewerghp_" + "A" * 36, id="embedded-github"),
    pytest.param("2sk-proj-" + "B" * 24 + ".one", id="embedded-openai"),
    pytest.param("modelAKIA" + "C" * 16 + "extra", id="embedded-aws"),
    pytest.param("AIza" + "A" * 33 + "_-", id="gemini"),
    pytest.param("model-AIza" + "B" * 35 + ".one", id="embedded-google-key"),
])
def test_sensitive_identity_rejected_without_running_or_logging(caplog, token):
    calls = []

    async def reviewer(_):
        calls.append(True)
        return "revision"

    caplog.set_level(logging.INFO, logger="libreevolve.core.critique_pool")
    with pytest.raises(ValueError) as error:
        run(review_proposal("original", [Reviewer("safe", reviewer), Reviewer(token, reviewer)],
                            lambda _: True))
    assert not calls
    assert token not in str(error.value)
    assert not caplog.records


def test_rankings_override_input_order_and_empty_pool_falls_back():
    async def call(text):
        return text
    result = run(review_proposal("original", [Reviewer("a", lambda _: call("one")),
                                             Reviewer("b", lambda _: call("two"))],
                                 lambda _: True, policy="best_ranked",
                                 rankings={"a": 1, "b": 2}))
    assert (result.proposal, result.selected_reviewers) == ("two", ("b",))
    empty = run(review_proposal("original", [], lambda _: True))
    assert (empty.proposal, empty.selected_reviewers, empty.outcomes) == ("original", (), ())


def test_reviewer_cancellation_propagates():
    async def scenario():
        started = asyncio.Event()
        stopped = asyncio.Event()
        async def waiting(_):
            started.set()
            try:
                await asyncio.Event().wait()
            finally:
                stopped.set()
        async def cancelled(_):
            await started.wait()
            raise asyncio.CancelledError()
        with pytest.raises(asyncio.CancelledError):
            await review_proposal("original", [Reviewer("a", cancelled), Reviewer("b", waiting)],
                                  lambda _: True)
        assert stopped.is_set()
    run(scenario())


@pytest.mark.parametrize("kind", ["provider", "anthropic", "ollama", "future", "grouped"])
@pytest.mark.parametrize("origin", ["reviewer", "validator"])
def test_provider_cancellation_propagates_and_stops_sibling(kind, origin):
    async def scenario():
        started = asyncio.Event()
        stopped = asyncio.Event()
        token = ProviderCancelToken()
        token.cancel()
        if kind == "grouped":
            cancellation = ExceptionGroup("review", [
                ValueError("other failure"),
                ExceptionGroup("nested", [CodexCallCancelledError("cancelled")]),
            ])
        elif kind == "provider":
            try:
                token.raise_if_cancelled()
            except ProviderCallCancelled as exc:
                cancellation = exc
        elif kind == "future":
            cancellation = CancelledError()
        elif kind == "anthropic":
            cancellation = AnthropicCancelledError("cancelled")
        else:
            cancellation = OllamaCallCancelledError("cancelled")

        async def waiting(_):
            started.set()
            try:
                await asyncio.Event().wait()
            finally:
                stopped.set()

        async def child():
            raise cancellation

        async def reviewer(_):
            await started.wait()
            if origin == "reviewer" and kind == "grouped":
                async with asyncio.TaskGroup() as group:
                    group.create_task(child())
                return "unexpected"
            if origin == "reviewer":
                raise cancellation
            return "revision"

        def validate(_):
            raise cancellation

        with pytest.raises(type(cancellation)) as error:
            await asyncio.wait_for(review_proposal(
                "original", [Reviewer("a", reviewer), Reviewer("b", waiting)], validate), 1)
        if origin == "reviewer" and kind == "grouped":
            assert error.value.exceptions == (cancellation,)
        else:
            assert error.value is cancellation
        assert stopped.is_set()
    run(scenario())


@pytest.mark.parametrize("origin", ["reviewer", "validator"])
@pytest.mark.parametrize("mode", ["codex", "adapter", "nested"])
def test_generation_cancellation_stops_waiting_sibling(origin, mode, tmp_path):
    backend = CodexCLIBackend(cwd=str(tmp_path), codex_home=str(tmp_path / "auth"))
    event = threading.Event()
    event.set()

    async def scenario():
        started = asyncio.Event()
        stopped = asyncio.Event()

        async def waiting(_):
            started.set()
            try:
                await asyncio.Event().wait()
            finally:
                stopped.set()

        def generate(prompt):
            if mode == "codex":
                return backend.generate_cancellable(prompt, cancel_event=event)
            try:
                return run_generation(
                    TextBackendAdapter(backend), GenerationRequest(prompt=prompt), cancel_event=event,
                ).text
            except ProviderAdapterError as exc:
                if mode == "nested":
                    raise ExceptionGroup("outer", [
                        ValueError("other failure"), ExceptionGroup("inner", [exc]),
                    ])
                raise

        async def reviewer(original):
            await started.wait()
            if origin == "reviewer":
                return generate(original)
            return "revision"

        def validate(revision):
            generate(revision)
            return True

        expected = {"codex": CodexCallCancelledError, "adapter": ProviderAdapterError,
                    "nested": ExceptionGroup}
        with pytest.raises(expected[mode]) as error:
            await asyncio.wait_for(review_proposal(
                "original", [Reviewer("a", reviewer), Reviewer("b", waiting)], validate), 1)
        if mode == "codex":
            assert "before process launch" in str(error.value)
        else:
            exc = error.value if mode == "adapter" else error.value.exceptions[1].exceptions[0]
            assert exc.kind is ProviderErrorKind.CANCELLED
            assert exc.error_type == "CancelledBeforeSend"
        assert stopped.is_set()

    run(scenario())
