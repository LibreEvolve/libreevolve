"""Offline tests for the per-provider token-bucket rate limiter.

Every test drives time through an injected fake clock; nothing sleeps in real
time and nothing touches the network.
"""

from __future__ import annotations

import asyncio
import threading

import pytest

from libreevolve.llm.ensemble import LLMEnsemble
from libreevolve.llm.rate_limiter import (
    MAX_RETRY_AFTER_SEC,
    ProviderRateLimiter,
    RateLimitSpec,
    RateLimitWaitExceeded,
    parse_retry_after,
    provider_rate_limit_key,
    rate_limiter_from_backend_specs,
    retry_after_from_exception,
)


class FakeClock:
    def __init__(self, now: float = 1000.0) -> None:
        self.now = now
        self.sleeps: list[float] = []

    def __call__(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds

    async def async_sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds
        await asyncio.sleep(0)


def make_limiter(clock: FakeClock, limits, **kwargs) -> ProviderRateLimiter:
    return ProviderRateLimiter(
        limits,
        clock=clock,
        sleep=clock.sleep,
        async_sleep=clock.async_sleep,
        **kwargs,
    )


# -- spec validation ---------------------------------------------------------


def test_spec_validation_rejects_bad_limits() -> None:
    assert RateLimitSpec().is_unlimited
    with pytest.raises(ValueError):
        RateLimitSpec(max_requests_per_minute=0)
    with pytest.raises(ValueError):
        RateLimitSpec(max_tokens_per_minute=True)  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="unsupported fields"):
        RateLimitSpec.from_mapping({"rpm": 5})
    with pytest.raises(ValueError, match="positive integer"):
        RateLimitSpec.from_mapping({"max_concurrent_requests": 1.5})
    spec = RateLimitSpec.from_mapping({"max_requests_per_minute": 3})
    assert spec.to_record() == {
        "max_requests_per_minute": 3,
        "max_tokens_per_minute": None,
        "max_concurrent_requests": None,
    }


def test_limiter_validation() -> None:
    clock = FakeClock()
    with pytest.raises(ValueError):
        make_limiter(clock, {"": {}})
    with pytest.raises(ValueError, match="throttle_factor"):
        make_limiter(clock, {"a/b": {}}, throttle_factor=1.5)
    limiter = make_limiter(clock, {"a/b": {}})
    with pytest.raises(KeyError):
        limiter.acquire("missing/key")
    with pytest.raises(ValueError):
        limiter.acquire("a/b", tokens=-1)
    with pytest.raises(ValueError):
        limiter.acquire("a/b", max_wait_sec=float("nan"))


# -- RPM pacing --------------------------------------------------------------


def test_rpm_bursts_to_capacity_then_paces_deterministically() -> None:
    clock = FakeClock()
    limiter = make_limiter(clock, {"codex/m": {"max_requests_per_minute": 3}})
    granted_at = []
    for _ in range(6):
        lease = limiter.acquire("codex/m")
        granted_at.append(clock.now - 1000.0)
        lease.release()
    # Burst of three, then one permit every 20 s (3 per minute).
    assert granted_at == pytest.approx([0, 0, 0, 20, 40, 60])
    assert clock.sleeps == pytest.approx([20, 20, 20])
    snap = limiter.snapshot()["keys"]["codex/m"]
    assert snap["granted"] == 6 and snap["waited"] == 3
    assert snap["total_wait_sec"] == pytest.approx(60)


def test_bucket_refill_is_capped_at_capacity() -> None:
    clock = FakeClock()
    limiter = make_limiter(clock, {"k/m": {"max_requests_per_minute": 2}})
    for _ in range(2):
        limiter.acquire("k/m").release()
    clock.now += 3600  # an idle hour refills at most one minute's quota
    for _ in range(2):
        limiter.acquire("k/m").release()
    assert clock.sleeps == []
    limiter.acquire("k/m").release()
    assert clock.sleeps == pytest.approx([30])


def test_lease_record_reports_wait_and_reason() -> None:
    clock = FakeClock()
    limiter = make_limiter(clock, {"k/m": {"max_requests_per_minute": 1}})
    first = limiter.acquire("k/m")
    assert first.wait_sec == 0 and first.wait_reasons == ()
    second = limiter.acquire("k/m")
    record = second.record()
    assert record["wait_sec"] == pytest.approx(60)
    assert record["wait_reasons"] == ["requests_per_minute"]
    assert record["key"] == "k/m"


# -- TPM pacing --------------------------------------------------------------


def test_tpm_paces_by_reserved_tokens_independently_of_rpm() -> None:
    clock = FakeClock()
    limiter = make_limiter(
        clock,
        {"k/m": {"max_requests_per_minute": 100, "max_tokens_per_minute": 600}},
    )
    limiter.acquire("k/m", tokens=500).release()
    lease = limiter.acquire("k/m", tokens=300)
    # 100 left; need 200 more at 10 tokens/s.
    assert clock.sleeps == pytest.approx([20])
    assert lease.wait_reasons == ("tokens_per_minute",)


def test_settle_refunds_and_charges_actual_usage() -> None:
    clock = FakeClock()
    limiter = make_limiter(clock, {"k/m": {"max_tokens_per_minute": 600}})
    lease = limiter.acquire("k/m", tokens=600)
    lease.release()
    assert lease.settle(150) == -450  # refund the over-estimate
    with pytest.raises(RuntimeError):
        lease.settle(10)
    limiter.acquire("k/m", tokens=450).release()
    assert clock.sleeps == []

    over = limiter.acquire("k/m", tokens=0)
    assert over.settle(120) == 120  # under-estimate charged as debt
    limiter.acquire("k/m", tokens=60).release()
    # Level was -120 after settle; need 180 tokens at 10/s.
    assert clock.sleeps == pytest.approx([18])
    snap = limiter.snapshot()["keys"]["k/m"]
    assert snap["settled_token_adjustment"] == -450 + 120


def test_oversized_request_waits_for_full_bucket_then_goes_into_debt() -> None:
    clock = FakeClock()
    limiter = make_limiter(clock, {"k/m": {"max_tokens_per_minute": 60}})
    limiter.acquire("k/m", tokens=30).release()
    big = limiter.acquire("k/m", tokens=150)
    assert clock.sleeps == pytest.approx([30])  # refills to capacity (60) only
    big.release()
    limiter.acquire("k/m", tokens=1).release()
    # Level is 60 - 150 = -90; one token needs 91 s at 1/s.
    assert clock.sleeps[-1] == pytest.approx(91)


# -- concurrency -------------------------------------------------------------


def test_concurrency_limit_blocks_until_release_sync() -> None:
    clock = FakeClock()
    limiter = make_limiter(clock, {"k/m": {"max_concurrent_requests": 1}})
    held = limiter.acquire("k/m")
    acquired = threading.Event()
    result: list[object] = []

    def worker() -> None:
        lease = limiter.acquire("k/m")
        result.append(lease)
        acquired.set()
        lease.release()

    thread = threading.Thread(target=worker, daemon=True)
    thread.start()
    # Deterministic handshake: wait until the worker is queued.
    for _ in range(10_000):
        if limiter.snapshot()["keys"]["k/m"]["queued"] == 1:
            break
        threading.Event().wait(0.001)
    assert limiter.snapshot()["keys"]["k/m"]["queued"] == 1
    assert not acquired.is_set()
    held.release()
    held.release()  # idempotent
    assert acquired.wait(5)
    thread.join(5)
    snap = limiter.snapshot()["keys"]["k/m"]
    assert snap["in_flight"] == 0 and snap["max_in_flight"] == 1
    assert clock.sleeps == []


def test_concurrency_wait_exceeded_with_zero_budget() -> None:
    clock = FakeClock()
    limiter = make_limiter(clock, {"k/m": {"max_concurrent_requests": 1}})
    with limiter.limit("k/m"):
        with pytest.raises(RateLimitWaitExceeded) as info:
            limiter.acquire("k/m", max_wait_sec=0)
    assert info.value.reason == "concurrency"
    snap = limiter.snapshot()["keys"]["k/m"]
    assert snap["queued"] == 0 and snap["wait_exceeded"] == 1


def test_rate_wait_exceeded_does_not_sleep_or_consume() -> None:
    clock = FakeClock()
    limiter = make_limiter(clock, {"k/m": {"max_requests_per_minute": 1}})
    limiter.acquire("k/m").release()
    with pytest.raises(RateLimitWaitExceeded) as info:
        limiter.acquire("k/m", max_wait_sec=30)
    assert info.value.reason == "requests_per_minute"
    assert clock.sleeps == []
    lease = limiter.acquire("k/m", max_wait_sec=60)
    assert lease.wait_sec == pytest.approx(60)


def test_async_concurrency_bound_and_fifo_order() -> None:
    clock = FakeClock()
    limiter = make_limiter(clock, {"k/m": {"max_concurrent_requests": 2}})
    order: list[int] = []
    active = 0
    peak = 0

    async def main() -> None:
        nonlocal active, peak
        release_gates = [asyncio.Event() for _ in range(5)]

        async def job(i: int) -> None:
            nonlocal active, peak
            async with await limiter.acquire_async("k/m") as _lease:
                order.append(i)
                active += 1
                peak = max(peak, active)
                await release_gates[i].wait()
                active -= 1

        tasks = []
        for i in range(5):
            tasks.append(asyncio.create_task(job(i)))
            await asyncio.sleep(0)
        for _ in range(5):
            await asyncio.sleep(0)
        assert order == [0, 1]
        for i in range(5):
            release_gates[i].set()
            for _ in range(5):
                await asyncio.sleep(0)
        await asyncio.gather(*tasks)

    asyncio.run(main())
    assert order == [0, 1, 2, 3, 4]
    assert peak == 2
    assert clock.sleeps == []


# -- fairness ----------------------------------------------------------------


def test_async_fifo_fairness_small_request_does_not_overtake() -> None:
    clock = FakeClock()
    limiter = make_limiter(clock, {"k/m": {"max_tokens_per_minute": 60}})
    grants: list[tuple[str, float]] = []

    async def main() -> None:
        first = await limiter.acquire_async("k/m", tokens=60)
        first.release()

        async def job(name: str, tokens: int) -> None:
            lease = await limiter.acquire_async("k/m", tokens=tokens)
            grants.append((name, clock.now - 1000.0))
            lease.release()

        big = asyncio.create_task(job("big", 60))
        await asyncio.sleep(0)
        small = asyncio.create_task(job("small", 1))
        await asyncio.gather(big, small)

    asyncio.run(main())
    # The 1-token request could fit after 1 s, but must not jump the queue.
    assert [name for name, _ in grants] == ["big", "small"]
    assert grants[0][1] == pytest.approx(60)
    assert grants[1][1] == pytest.approx(61)


def test_async_rpm_pacing_across_many_waiters() -> None:
    clock = FakeClock()
    limiter = make_limiter(clock, {"k/m": {"max_requests_per_minute": 2}})
    grants: list[tuple[int, float]] = []

    async def main() -> None:
        async def job(i: int) -> None:
            lease = await limiter.acquire_async("k/m")
            grants.append((i, clock.now - 1000.0))
            lease.release()

        tasks = []
        for i in range(5):
            tasks.append(asyncio.create_task(job(i)))
            await asyncio.sleep(0)
        await asyncio.gather(*tasks)

    asyncio.run(main())
    assert [i for i, _ in grants] == [0, 1, 2, 3, 4]
    assert [t for _, t in grants] == pytest.approx([0, 0, 30, 60, 90])


def test_independent_keys_do_not_block_each_other() -> None:
    clock = FakeClock()
    limiter = make_limiter(
        clock,
        {
            "a/m": {"max_requests_per_minute": 1},
            "b/m": {"max_requests_per_minute": 1},
        },
    )
    limiter.acquire("a/m").release()
    limiter.acquire("b/m").release()
    assert clock.sleeps == []


def test_async_cancellation_removes_waiter_and_wakes_next() -> None:
    clock = FakeClock()
    limiter = make_limiter(clock, {"k/m": {"max_concurrent_requests": 1}})

    async def main() -> list[str]:
        events: list[str] = []
        held = await limiter.acquire_async("k/m")

        async def job(name: str) -> None:
            lease = await limiter.acquire_async("k/m")
            events.append(name)
            lease.release()

        doomed = asyncio.create_task(job("doomed"))
        await asyncio.sleep(0)
        survivor = asyncio.create_task(job("survivor"))
        await asyncio.sleep(0)
        doomed.cancel()
        with pytest.raises(asyncio.CancelledError):
            await doomed
        assert limiter.snapshot()["keys"]["k/m"]["queued"] == 1
        held.release()
        await survivor
        return events

    assert asyncio.run(main()) == ["survivor"]
    assert limiter.snapshot()["keys"]["k/m"]["queued"] == 0


# -- adaptive 429 feedback ---------------------------------------------------


def test_retry_after_pauses_admission_and_refill() -> None:
    clock = FakeClock()
    limiter = make_limiter(clock, {"k/m": {"max_requests_per_minute": 60}})
    limiter.acquire("k/m").release()
    record = limiter.record_rate_limited("k/m", retry_after_sec=10)
    assert record["mode"] == "retry_after_pause"
    assert record["blocked_until_monotonic_sec"] == pytest.approx(1010)
    lease = limiter.acquire("k/m")
    # 10 s paused (no refill), then 1 s to refill one permit at 1/s.
    assert clock.now - 1000.0 == pytest.approx(11)
    assert set(lease.wait_reasons) == {"retry_after", "requests_per_minute"}
    assert limiter.snapshot()["keys"]["k/m"]["throttle_events"] == 1


def test_retry_after_blocks_concurrency_only_keys() -> None:
    clock = FakeClock()
    limiter = make_limiter(clock, {"k/m": {"max_concurrent_requests": 4}})
    limiter.record_rate_limited("k/m", retry_after_sec=5)
    limiter.acquire("k/m").release()
    assert clock.sleeps == pytest.approx([5])


def test_missing_retry_after_slows_refill_for_cooldown() -> None:
    clock = FakeClock()
    limiter = make_limiter(
        clock,
        {"k/m": {"max_requests_per_minute": 60}},
        throttle_factor=0.5,
        throttle_cooldown_sec=30,
    )
    record = limiter.record_rate_limited("k/m")
    assert record["mode"] == "slowed_refill"
    assert record["slow_factor"] == 0.5
    limiter.acquire("k/m").release()
    # Bucket emptied; refill at 0.5 permits/s -> 2 s.
    assert clock.sleeps == pytest.approx([2])
    clock.now += 40  # past the cooldown: 28 s slow (14) + 12 s normal (12)
    snap = limiter.snapshot()["keys"]["k/m"]["requests_bucket"]
    assert snap["level"] == pytest.approx(26)
    assert snap["slow_factor"] == 1.0


def test_parse_retry_after_forms() -> None:
    assert parse_retry_after("7") == 7.0
    assert parse_retry_after(2.5) == 2.5
    assert parse_retry_after("-3") == 0.0
    assert parse_retry_after("99999") == MAX_RETRY_AFTER_SEC
    assert parse_retry_after("soon") is None
    assert parse_retry_after(True) is None
    assert parse_retry_after(None) is None
    assert parse_retry_after("inf") is None
    wall = 784111777.0  # Sun, 06 Nov 1994 08:49:37 GMT
    assert parse_retry_after("Sun, 06 Nov 1994 08:49:57 GMT", now_wall=wall) == pytest.approx(20)


def test_retry_after_from_exception_sources() -> None:
    class Direct(Exception):
        retry_after = 4

    class Response:
        headers = {"Retry-After": "9"}

    class Nested(Exception):
        response = Response()

    class Headers(Exception):
        headers = {"retry-after": "3"}

    assert retry_after_from_exception(Direct()) == 4
    assert retry_after_from_exception(Nested()) == 9
    assert retry_after_from_exception(Headers()) == 3
    assert retry_after_from_exception(ValueError()) is None


# -- backend specs -----------------------------------------------------------


def test_rate_limiter_from_backend_specs_shares_provider_model_keys() -> None:
    clock = FakeClock()
    limiter, keys = rate_limiter_from_backend_specs(
        [
            {"type": "codex", "model": "m1", "max_requests_per_minute": 5},
            {"type": "codex", "model": "m1", "max_requests_per_minute": 5},
            {"type": "codex", "model": "m2"},
        ],
        clock=clock,
        sleep=clock.sleep,
    )
    assert keys == ["codex/m1", "codex/m1", None]
    assert limiter is not None and limiter.keys == ("codex/m1",)
    assert provider_rate_limit_key("codex", "m1") == "codex/m1"
    with pytest.raises(ValueError, match="conflict"):
        rate_limiter_from_backend_specs(
            [
                {"type": "codex", "model": "m1", "max_requests_per_minute": 5},
                {"type": "codex", "model": "m1", "max_requests_per_minute": 6},
            ]
        )
    assert rate_limiter_from_backend_specs([{"type": "codex", "model": "m"}]) == (None, [None])


# -- LLMEnsemble seam --------------------------------------------------------


class FakeBackend:
    def __init__(self, name: str, responses: list[object], clock: FakeClock) -> None:
        self._name = name
        self.responses = list(responses)
        self.clock = clock
        self.called_at: list[float] = []
        self.provider_response_metadata: dict = {}

    @property
    def name(self) -> str:
        return self._name

    def generate(self, prompt: str, **kwargs) -> str:
        self.called_at.append(self.clock.now - 1000.0)
        item = self.responses.pop(0)
        if isinstance(item, Exception):
            raise item
        return item


class RateLimited(Exception):
    status_code = 429

    def __init__(self, retry_after: object = None) -> None:
        super().__init__("too many requests")
        self.headers = {} if retry_after is None else {"Retry-After": retry_after}


def test_ensemble_rejects_inconsistent_seam() -> None:
    clock = FakeClock()
    limiter = make_limiter(clock, {"codex/m": {"max_requests_per_minute": 1}})
    backend = FakeBackend("b", ["ok"], clock)
    with pytest.raises(ValueError, match="requires rate_limiter"):
        LLMEnsemble([backend], rate_limit_keys=["codex/m"])
    with pytest.raises(ValueError, match="one key"):
        LLMEnsemble([backend], rate_limiter=limiter)
    with pytest.raises(ValueError, match="not a key"):
        LLMEnsemble([backend], rate_limiter=limiter, rate_limit_keys=["other/m"])


def test_ensemble_without_limiter_has_no_rate_limit_record() -> None:
    clock = FakeClock()
    ensemble = LLMEnsemble([FakeBackend("b", ["ok"], clock)])
    ensemble.generate("prompt")
    assert "rate_limit" not in ensemble.last_call
    assert ensemble.rate_limit_snapshot() is None


def test_ensemble_paces_attempts_and_records_leases() -> None:
    clock = FakeClock()
    limiter = make_limiter(clock, {"codex/m": {"max_requests_per_minute": 2}})
    backend = FakeBackend("b", ["one", "two", "three"], clock)
    ensemble = LLMEnsemble([backend], rate_limiter=limiter, rate_limit_keys=["codex/m"])
    for _ in range(3):
        ensemble.generate("prompt")
    assert backend.called_at == pytest.approx([0, 0, 30])
    record = ensemble.last_call["rate_limit"]
    assert record["key"] == "codex/m" and record["limited"] is True
    assert record["lease"]["wait_sec"] == pytest.approx(30)
    assert record["throttle"] is None
    assert ensemble.rate_limit_snapshot()["keys"]["codex/m"]["granted"] == 3


def test_ensemble_reserves_prompt_and_output_tokens_and_settles_usage() -> None:
    clock = FakeClock()
    limiter = make_limiter(clock, {"codex/m": {"max_tokens_per_minute": 600}})
    backend = FakeBackend("b", ["ok"], clock)
    backend.provider_response_metadata = {"usage": {"input_tokens": 10, "output_tokens": 20}}
    ensemble = LLMEnsemble(
        [backend],
        backend_metadata=[{"context_window_tokens": 4000, "reserved_output_tokens": 100}],
        rate_limiter=limiter,
        rate_limit_keys=["codex/m"],
    )
    ensemble.generate("x" * 40)  # 10 estimated prompt tokens + 100 output
    lease = ensemble.last_call["rate_limit"]["lease"]
    assert lease["reserved_tokens"] == 110
    assert lease["settled_tokens"] == 30
    snap = limiter.snapshot()["keys"]["codex/m"]
    assert snap["settled_token_adjustment"] == -80
    assert snap["tokens_bucket"]["level"] == pytest.approx(570)


def test_ensemble_429_retry_after_throttles_next_attempt() -> None:
    clock = FakeClock()
    limiter = make_limiter(clock, {"codex/m": {"max_requests_per_minute": 60}})
    backend = FakeBackend("b", [RateLimited("12"), "ok"], clock)
    ensemble = LLMEnsemble(
        [backend],
        max_retries=1,
        rate_limiter=limiter,
        rate_limit_keys=["codex/m"],
    )
    text, idx = ensemble.generate("prompt")
    assert (text, idx) == ("ok", 0)
    failed, succeeded = ensemble.call_history[-2:]
    assert failed["provider_failure_category"] == "rate_limit"
    throttle = failed["rate_limit"]["throttle"]
    assert throttle["retry_after_sec"] == 12 and throttle["mode"] == "retry_after_pause"
    # Retry waits out Retry-After (12 s) plus one permit refill (1 s).
    assert backend.called_at == pytest.approx([0, 13])
    assert succeeded["rate_limit"]["lease"]["wait_sec"] == pytest.approx(13)


def test_ensemble_429_without_retry_after_slows_refill() -> None:
    clock = FakeClock()
    limiter = make_limiter(
        clock,
        {"codex/m": {"max_requests_per_minute": 60}},
        throttle_factor=0.25,
    )
    backend = FakeBackend("b", [RateLimited(), "ok"], clock)
    ensemble = LLMEnsemble(
        [backend], max_retries=1, rate_limiter=limiter, rate_limit_keys=["codex/m"]
    )
    ensemble.generate("prompt")
    assert backend.called_at == pytest.approx([0, 4])


def test_ensemble_non_429_error_does_not_throttle() -> None:
    clock = FakeClock()
    limiter = make_limiter(clock, {"codex/m": {"max_requests_per_minute": 60}})
    backend = FakeBackend("b", [RuntimeError("boom"), "ok"], clock)
    ensemble = LLMEnsemble(
        [backend], max_retries=1, rate_limiter=limiter, rate_limit_keys=["codex/m"]
    )
    ensemble.generate("prompt")
    assert ensemble.call_history[0]["rate_limit"]["throttle"] is None
    assert backend.called_at == pytest.approx([0, 0])
    assert limiter.snapshot()["keys"]["codex/m"]["in_flight"] == 0


def test_ensemble_unlimited_backend_key_skips_limiter() -> None:
    clock = FakeClock()
    limiter = make_limiter(clock, {"codex/a": {"max_requests_per_minute": 1}})
    limited = FakeBackend("a", [RuntimeError("down")], clock)
    free = FakeBackend("b", ["ok"], clock)
    ensemble = LLMEnsemble(
        [limited, free],
        rate_limiter=limiter,
        rate_limit_keys=["codex/a", None],
    )
    ensemble.generate("prompt")
    records = {r["backend_idx"]: r["rate_limit"] for r in ensemble.call_history}
    assert records[0]["limited"] is True
    assert records[1] == {"key": None, "limited": False, "lease": None, "throttle": None}
