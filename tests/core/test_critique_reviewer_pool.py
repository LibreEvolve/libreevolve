import asyncio
from concurrent.futures import CancelledError
import logging
import threading

import pytest

from libreevolve.core.critique_pool import (
    ReviewResult, Reviewer, ReviewerOutcome, _log_review_improvement, review_proposal,
)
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


def test_review_improvement_logs_selected_consensus_supporters_in_reviewer_order(caplog):
    async def response(text):
        return text

    result = run(review_proposal("original body", [
        Reviewer("x-reviewer", lambda _: response("alternative x")),
        Reviewer("y-reviewer", lambda _: response("alternative y")),
        Reviewer("z-reviewer", lambda _: response("alternative y")),
    ], lambda _: True, policy="consensus"))
    caplog.set_level(logging.INFO, logger="libreevolve.core.critique_pool")

    _log_review_improvement("original body", result, original_score=2, selected_score=5)

    records = [record.getMessage() for record in caplog.records]
    assert len(records) == 3
    assert [f"reviewer={identity}" in record for identity, record in zip(
        ("x-reviewer", "y-reviewer", "z-reviewer"), records)] == [True, True, True]
    assert "status=accepted selected=false improvement_delta=None" in records[0]
    assert "status=accepted selected=true improvement_delta=3.000000" in records[1]
    assert "status=accepted selected=true improvement_delta=3.000000" in records[2]
    assert "original body" not in caplog.text and "alternative y" not in caplog.text
    assert "original_score" not in caplog.text and "selected_score" not in caplog.text


@pytest.mark.parametrize("original_score,selected_score,expected", [
    (5, 2, "-3.000000"), (2, 2, "0.000000"),
])
def test_review_improvement_preserves_negative_and_zero(original_score, selected_score, expected, caplog):
    async def call(_):
        return "changed"
    result = run(review_proposal("before", [Reviewer("a", call)], lambda _: True))
    caplog.set_level(logging.INFO, logger="libreevolve.core.critique_pool")

    _log_review_improvement("before", result, original_score=original_score,
                            selected_score=selected_score)

    assert f"improvement_delta={expected}" in caplog.text


@pytest.mark.parametrize("selected_score", [0.9999999, 1.0000001, 1.0])
def test_review_improvement_preserves_small_deltas_and_ties(selected_score, caplog):
    result = ReviewResult("changed", ("a",), (ReviewerOutcome("a", 0.1, "accepted"),))
    caplog.set_level(logging.INFO, logger="libreevolve.core.critique_pool")

    _log_review_improvement("before", result, original_score=1.0, selected_score=selected_score)

    logged_delta = float(caplog.records[0].getMessage().split("improvement_delta=")[1])
    expected = selected_score - 1.0
    assert (logged_delta > 0) == (expected > 0)
    assert (logged_delta < 0) == (expected < 0)
    if expected:
        assert logged_delta == pytest.approx(expected)


@pytest.mark.parametrize("original_score,selected_score,expected", [
    (9007199254740993, 9007199254740992.0, "-1.000000"),
    (9007199254740992.0, 9007199254740993, "1.000000"),
])
def test_review_improvement_subtracts_mixed_scores_exactly(
        original_score, selected_score, expected, caplog):
    result = ReviewResult("changed", ("a",), (ReviewerOutcome("a", 0.1, "accepted"),))
    caplog.set_level(logging.INFO, logger="libreevolve.core.critique_pool")

    _log_review_improvement("before", result, original_score=original_score,
                            selected_score=selected_score)

    assert f"improvement_delta={expected}" in caplog.text


@pytest.mark.parametrize("selected_score", [0.00000051, -0.00000051, 0.00000149, -0.00000149])
def test_review_improvement_preserves_small_delta_magnitude(selected_score, caplog):
    result = ReviewResult("changed", ("a",), (ReviewerOutcome("a", 0.1, "accepted"),))
    caplog.set_level(logging.INFO, logger="libreevolve.core.critique_pool")

    _log_review_improvement("before", result, original_score=0.0, selected_score=selected_score)

    logged_delta = float(caplog.records[0].getMessage().split("improvement_delta=")[1])
    assert logged_delta == pytest.approx(selected_score, rel=1e-6, abs=0)


@pytest.mark.parametrize("scores", [(-1e308, 1e308), (1e308, -1e308),
                                    (-(10**308), 10**308)])
def test_review_improvement_rejects_overflow_before_any_logs(scores, caplog):
    result = ReviewResult("changed", ("b",), (
        ReviewerOutcome("a", 0.1, "accepted"), ReviewerOutcome("b", 0.1, "accepted"),
    ))
    caplog.set_level(logging.INFO, logger="libreevolve.core.critique_pool")

    with pytest.raises(ValueError, match="delta"):
        _log_review_improvement("before", result, original_score=scores[0], selected_score=scores[1])
    assert not caplog.records


def test_review_improvement_does_not_log_best_ranked_preferences(caplog):
    async def first(_):
        return "first revision"
    async def second(_):
        return "selected revision"
    result = run(review_proposal("before", [Reviewer("a", first), Reviewer("b", second)],
                                 lambda _: True, policy="best_ranked", rankings={"a": 237, "b": 941}))
    caplog.set_level(logging.INFO, logger="libreevolve.core.critique_pool")

    _log_review_improvement("before", result, original_score=10, selected_score=14)

    assert len(caplog.records) == 2
    assert "rank" not in caplog.text


@pytest.mark.parametrize("scores", [
    (None, None), (2, None), (None, 5), (True, 5), (2, False),
    (float("nan"), 5), (2, float("inf")), (10**400, 5),
])
def test_review_improvement_requires_valid_paired_scores_before_logging(scores, caplog):
    async def call(_):
        return "changed"
    result = run(review_proposal("before", [Reviewer("a", call)], lambda _: True))
    caplog.set_level(logging.INFO, logger="libreevolve.core.critique_pool")
    before = len(caplog.records)

    if scores == (None, None):
        _log_review_improvement("before", result)
    else:
        with pytest.raises(ValueError):
            _log_review_improvement("before", result, original_score=scores[0], selected_score=scores[1])
    assert len(caplog.records) == before + (1 if scores == (None, None) else 0)


@pytest.mark.parametrize("selected_text", ["before", None])
def test_review_improvement_has_no_attribution_for_unchanged_or_fallback(selected_text, caplog):
    if selected_text is None:
        async def reject(_):
            return "unchanged"
        result = run(review_proposal("before", [Reviewer("a", reject)], lambda _: False))
    else:
        async def call(_):
            return selected_text
        result = run(review_proposal("before", [Reviewer("a", call)], lambda _: True))
    caplog.set_level(logging.INFO, logger="libreevolve.core.critique_pool")

    _log_review_improvement("before", result, original_score=2, selected_score=5)

    assert "improvement_delta=None" in caplog.text


def test_review_improvement_rejects_invalid_identity_before_logging(caplog):
    result = ReviewResult("changed", ("safe",), (
        ReviewerOutcome("safe", 0.1, "accepted"), ReviewerOutcome("bad identity", 0.1, "accepted"),
    ))
    caplog.set_level(logging.INFO, logger="libreevolve.core.critique_pool")

    with pytest.raises(ValueError):
        _log_review_improvement("before", result, original_score=2, selected_score=5)
    assert not caplog.records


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
