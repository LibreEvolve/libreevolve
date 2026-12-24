"""Per-provider/model token-bucket rate limiting for LLM requests.

Sources: arXiv:2506.13131 (AlphaEvolve) Sections 2.2 and 2.6 describe an
asynchronous pipeline that fans many sampler requests out to an LLM
ensemble. Unbounded fan-out against a provider quota produces bursts of
HTTP 429 failures. This module paces requests before they reach a backend.

Each limit key (normally ``"<provider>/<model>"``) has independent, optional
limits:

* ``max_requests_per_minute``: a token bucket of request permits. Its
  capacity is one minute's quota and it refills continuously at
  ``limit / 60`` permits per second.
* ``max_tokens_per_minute``: a token bucket of LLM tokens. A request reserves
  an estimate up front; :meth:`RateLimitLease.settle` later charges or
  refunds the difference against the provider-reported usage. A request
  larger than the bucket's capacity waits for a full bucket and then drives it
  into debt, so it is admitted rather than deadlocked.
* ``max_concurrent_requests``: a semaphore bound on in-flight leases.

Waiters on one key are served strictly first-in, first-out: a later request
never overtakes an earlier one on the same key, even when it is smaller.
Different keys never block each other.

Adaptive 429 feedback (:meth:`ProviderRateLimiter.record_rate_limited`)
empties the key's buckets. With a ``Retry-After`` value, no request is granted
and the buckets do not refill until that delay has passed. Without one, the
buckets refill at ``throttle_factor`` times their normal rate for
``throttle_cooldown_sec``.

All timing comes from an injected ``clock`` and injected ``sleep`` /
``async_sleep`` functions, so pacing is deterministic under a fake clock. The
limiter is thread-safe; the synchronous :meth:`ProviderRateLimiter.acquire`
suits backends run through ``asyncio.to_thread`` (as the async sampler does),
and :meth:`ProviderRateLimiter.acquire_async` suits native coroutines. Waiting
for a concurrency slot uses a notification, which is woken by a release, not
by the injected clock; a ``max_wait_sec`` bound on that wait is measured in
real time by ``threading.Event.wait`` / ``asyncio.wait_for``.

This limiter paces local requests only. It does not observe or cap remote
billing, and provider quotas can still be exceeded by other clients sharing
the same account.
"""

from __future__ import annotations

import asyncio
from collections import deque
from collections.abc import Awaitable, Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from email.utils import parsedate_to_datetime
import math
import threading
import time
from typing import Any

RATE_LIMITER_SCHEMA = "libreevolve.provider_rate_limiter.v1"
RATE_LIMIT_FIELDS = (
    "max_requests_per_minute",
    "max_tokens_per_minute",
    "max_concurrent_requests",
)
MAX_RATE_LIMIT_VALUE = 1_000_000_000
MAX_RETRY_AFTER_SEC = 3600.0
DEFAULT_THROTTLE_FACTOR = 0.5
DEFAULT_THROTTLE_COOLDOWN_SEC = 60.0
_SECONDS_PER_MINUTE = 60.0
_EPSILON = 1e-9


class RateLimitWaitExceeded(TimeoutError):
    """Raised when admission would take longer than ``max_wait_sec``."""

    def __init__(self, key: str, max_wait_sec: float, reason: str) -> None:
        super().__init__(
            f"rate limit wait for {key!r} would exceed {max_wait_sec:g}s ({reason})"
        )
        self.key = key
        self.max_wait_sec = max_wait_sec
        self.reason = reason


def _validate_limit(name: str, value: object) -> int | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f"{name} must be a positive integer or null")
    if value < 1 or value > MAX_RATE_LIMIT_VALUE:
        raise ValueError(f"{name} must be between 1 and {MAX_RATE_LIMIT_VALUE}")
    return value


def _validate_seconds(name: str, value: object, *, allow_zero: bool = True) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{name} must be a finite number")
    number = float(value)
    if not math.isfinite(number) or number < 0 or (number == 0 and not allow_zero):
        qualifier = "non-negative" if allow_zero else "positive"
        raise ValueError(f"{name} must be a finite {qualifier} number")
    return number


def _validate_key(key: object) -> str:
    if not isinstance(key, str) or not key or len(key) > 256 or not key.isprintable():
        raise ValueError("rate limit key must be a non-empty printable string")
    return key


def _validate_token_count(name: str, value: object) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise ValueError(f"{name} must be a non-negative integer")
    return value


@dataclass(frozen=True)
class RateLimitSpec:
    """Independent optional limits for one provider/model key."""

    max_requests_per_minute: int | None = None
    max_tokens_per_minute: int | None = None
    max_concurrent_requests: int | None = None

    def __post_init__(self) -> None:
        for name in RATE_LIMIT_FIELDS:
            _validate_limit(name, getattr(self, name))

    @classmethod
    def from_mapping(cls, value: object, *, field: str = "rate_limit") -> "RateLimitSpec":
        if isinstance(value, RateLimitSpec):
            return value
        if not isinstance(value, Mapping):
            raise ValueError(f"{field} must be a mapping")
        unsupported = sorted(str(key) for key in value if key not in RATE_LIMIT_FIELDS)
        if unsupported:
            raise ValueError(f"{field} has unsupported fields {unsupported}")
        try:
            return cls(**{name: value.get(name) for name in RATE_LIMIT_FIELDS})
        except ValueError as exc:
            raise ValueError(f"{field}.{exc}") from None

    @property
    def is_unlimited(self) -> bool:
        return all(getattr(self, name) is None for name in RATE_LIMIT_FIELDS)

    def to_record(self) -> dict[str, int | None]:
        return {name: getattr(self, name) for name in RATE_LIMIT_FIELDS}


def provider_rate_limit_key(provider: object, model: object) -> str:
    """Return the canonical ``"<provider>/<model>"`` limit key."""

    if not isinstance(provider, str) or not provider:
        raise ValueError("provider must be a non-empty string")
    if not isinstance(model, str) or not model:
        raise ValueError("model must be a non-empty string")
    return _validate_key(f"{provider}/{model}")


def parse_retry_after(value: object, *, now_wall: float | None = None) -> float | None:
    """Parse a ``Retry-After`` value into seconds, or ``None`` if unusable.

    Accepts delta-seconds (number or numeric string) and HTTP-date strings.
    HTTP dates are measured against ``now_wall`` (default ``time.time()``).
    The result is clamped to ``[0, MAX_RETRY_AFTER_SEC]``.
    """

    if value is None or isinstance(value, bool):
        return None
    seconds: float | None = None
    if isinstance(value, (int, float)):
        seconds = float(value)
    elif isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        try:
            seconds = float(text)
        except ValueError:
            try:
                parsed = parsedate_to_datetime(text)
            except (TypeError, ValueError, IndexError):
                return None
            if parsed is None or parsed.tzinfo is None:
                return None
            wall = time.time() if now_wall is None else now_wall
            seconds = parsed.timestamp() - wall
    else:
        return None
    if seconds is None or not math.isfinite(seconds):
        return None
    return min(max(seconds, 0.0), MAX_RETRY_AFTER_SEC)


def retry_after_from_exception(exc: BaseException, *, now_wall: float | None = None) -> float | None:
    """Extract a ``Retry-After`` delay from a provider exception, if present.

    Looks at ``exc.retry_after``, then a ``Retry-After`` header on
    ``exc.headers`` or ``exc.response.headers`` (case-insensitive).
    """

    direct = parse_retry_after(getattr(exc, "retry_after", None), now_wall=now_wall)
    if direct is not None:
        return direct
    for holder in (exc, getattr(exc, "response", None)):
        headers = getattr(holder, "headers", None)
        if not isinstance(headers, Mapping):
            continue
        for name, value in headers.items():
            if isinstance(name, str) and name.lower() == "retry-after":
                parsed = parse_retry_after(value, now_wall=now_wall)
                if parsed is not None:
                    return parsed
    return None


class _TokenBucket:
    """Continuous-refill bucket. Not thread-safe; guarded by the limiter lock."""

    def __init__(self, per_minute: int, now: float) -> None:
        self.capacity = float(per_minute)
        self.rate = self.capacity / _SECONDS_PER_MINUTE
        self.level = self.capacity
        self.updated = now
        self.paused_until = -math.inf
        self.slow_until = -math.inf
        self.slow_factor = 1.0

    def _rate_segments(self, start: float, end: float) -> Iterator[tuple[float, float, float]]:
        """Yield ``(segment_start, segment_end, rate)`` covering ``[start, end)``."""

        cursor = start
        if cursor < self.paused_until:
            stop = min(end, self.paused_until)
            yield cursor, stop, 0.0
            cursor = stop
        if cursor < end and cursor < self.slow_until:
            stop = min(end, self.slow_until)
            yield cursor, stop, self.rate * self.slow_factor
            cursor = stop
        if cursor < end:
            yield cursor, end, self.rate

    def refill(self, now: float) -> None:
        if now <= self.updated:
            return
        gained = sum(
            (stop - begin) * rate for begin, stop, rate in self._rate_segments(self.updated, now)
        )
        self.level = min(self.capacity, self.level + gained)
        self.updated = now

    def wait_for(self, amount: float, now: float) -> float:
        """Seconds from ``now`` until the level reaches ``min(amount, capacity)``."""

        self.refill(now)
        target = min(amount, self.capacity)
        deficit = target - self.level
        if deficit <= _EPSILON:
            return 0.0
        cursor = now
        for begin, stop, rate in self._rate_segments(now, math.inf):
            if rate <= 0:
                cursor = stop
                continue
            span = stop - begin
            if deficit <= span * rate + _EPSILON:
                return cursor - now + deficit / rate
            deficit -= span * rate
            cursor = stop
        raise AssertionError("unreachable: an open-ended segment always refills")

    def consume(self, amount: float) -> None:
        self.level -= amount

    def refund(self, amount: float) -> None:
        self.level = min(self.capacity, self.level + amount)

    def throttle(self, now: float, *, retry_after: float | None, factor: float, cooldown: float) -> None:
        self.refill(now)
        self.level = min(self.level, 0.0)
        if retry_after is not None:
            self.paused_until = max(self.paused_until, now + retry_after)
        else:
            self.slow_until = max(self.slow_until, now + cooldown)
            self.slow_factor = factor

    def record(self, now: float) -> dict[str, float | None]:
        self.refill(now)
        return {
            "capacity": self.capacity,
            "level": self.level,
            "refill_per_sec": self.rate,
            "paused_until": self.paused_until if math.isfinite(self.paused_until) else None,
            "slowed_until": self.slow_until if math.isfinite(self.slow_until) else None,
            "slow_factor": self.slow_factor if self.slow_until > now else 1.0,
        }


class _Waiter:
    """FIFO queue entry with a wake signal for a sync or async waiter."""

    def __init__(self, loop: asyncio.AbstractEventLoop | None = None) -> None:
        self._loop = loop
        self.thread_event = threading.Event() if loop is None else None
        self.async_event = asyncio.Event() if loop is not None else None

    def clear(self) -> None:
        if self.thread_event is not None:
            self.thread_event.clear()
        else:
            assert self.async_event is not None
            self.async_event.clear()

    def wake(self) -> None:
        if self.thread_event is not None:
            self.thread_event.set()
            return
        assert self._loop is not None and self.async_event is not None
        try:
            self._loop.call_soon_threadsafe(self.async_event.set)
        except RuntimeError:
            # The waiter's loop is closed; nobody is left to wake.
            pass


@dataclass
class _Decision:
    granted: bool
    wait_sec: float | None = None  # None while waiting for a notification
    reason: str = ""


class _KeyState:
    def __init__(self, key: str, spec: RateLimitSpec, now: float) -> None:
        self.key = key
        self.spec = spec
        self.requests = (
            _TokenBucket(spec.max_requests_per_minute, now)
            if spec.max_requests_per_minute is not None
            else None
        )
        self.tokens = (
            _TokenBucket(spec.max_tokens_per_minute, now)
            if spec.max_tokens_per_minute is not None
            else None
        )
        self.in_flight = 0
        self.max_in_flight = 0
        self.queue: deque[_Waiter] = deque()
        self.blocked_until = -math.inf
        self.granted = 0
        self.waited = 0
        self.total_wait_sec = 0.0
        self.reserved_tokens = 0
        self.settled_token_adjustment = 0
        self.throttle_events = 0
        self.wait_exceeded = 0

    def try_grant(self, cost: int, now: float) -> _Decision:
        if now < self.blocked_until:
            return _Decision(False, self.blocked_until - now, "retry_after")
        limit = self.spec.max_concurrent_requests
        if limit is not None and self.in_flight >= limit:
            return _Decision(False, None, "concurrency")
        wait = 0.0
        reason = ""
        if self.requests is not None:
            request_wait = self.requests.wait_for(1.0, now)
            if request_wait > wait:
                wait, reason = request_wait, "requests_per_minute"
        if self.tokens is not None and cost > 0:
            token_wait = self.tokens.wait_for(float(cost), now)
            if token_wait > wait:
                wait, reason = token_wait, "tokens_per_minute"
        if wait > 0:
            return _Decision(False, wait, reason)
        if self.requests is not None:
            self.requests.consume(1.0)
        if self.tokens is not None and cost > 0:
            self.tokens.consume(float(cost))
        self.in_flight += 1
        self.max_in_flight = max(self.max_in_flight, self.in_flight)
        self.granted += 1
        self.reserved_tokens += cost
        return _Decision(True)

    def wake_head(self) -> None:
        if self.queue:
            self.queue[0].wake()


class RateLimitLease:
    """An admitted request. Release it when the provider call ends."""

    def __init__(
        self,
        limiter: "ProviderRateLimiter",
        key: str,
        reserved_tokens: int,
        wait_sec: float,
        granted_at: float,
        wait_reasons: tuple[str, ...],
    ) -> None:
        self._limiter = limiter
        self.key = key
        self.reserved_tokens = reserved_tokens
        self.wait_sec = wait_sec
        self.granted_at = granted_at
        self.wait_reasons = wait_reasons
        self.settled_tokens: int | None = None
        self.released = False

    def release(self) -> None:
        """Return the concurrency slot. Idempotent."""

        if self.released:
            return
        self.released = True
        self._limiter._release(self)

    def settle(self, actual_tokens: int) -> int:
        """Charge or refund the token bucket for actual usage, once.

        Returns the adjustment applied (positive = extra charge). Settling
        after :meth:`release` is allowed.
        """

        actual_tokens = _validate_token_count("actual_tokens", actual_tokens)
        if self.settled_tokens is not None:
            raise RuntimeError("rate limit lease is already settled")
        self.settled_tokens = actual_tokens
        return self._limiter._settle(self, actual_tokens)

    def record(self) -> dict[str, Any]:
        return {
            "schema": RATE_LIMITER_SCHEMA,
            "key": self.key,
            "reserved_tokens": self.reserved_tokens,
            "settled_tokens": self.settled_tokens,
            "wait_sec": self.wait_sec,
            "wait_reasons": list(self.wait_reasons),
            "granted_at_monotonic_sec": self.granted_at,
        }

    def __enter__(self) -> "RateLimitLease":
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.release()

    async def __aenter__(self) -> "RateLimitLease":
        return self

    async def __aexit__(self, exc_type, exc, tb) -> None:
        self.release()


class ProviderRateLimiter:
    """Thread-safe, FIFO-fair RPM/TPM/concurrency limiter keyed per provider/model."""

    def __init__(
        self,
        limits: Mapping[str, RateLimitSpec | Mapping[str, object]],
        *,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], object] = time.sleep,
        async_sleep: Callable[[float], Awaitable[object]] = asyncio.sleep,
        throttle_factor: float = DEFAULT_THROTTLE_FACTOR,
        throttle_cooldown_sec: float = DEFAULT_THROTTLE_COOLDOWN_SEC,
    ) -> None:
        if not isinstance(limits, Mapping):
            raise ValueError("limits must be a mapping of key to rate limit spec")
        for name, func in (("clock", clock), ("sleep", sleep), ("async_sleep", async_sleep)):
            if not callable(func):
                raise ValueError(f"{name} must be callable")
        factor = _validate_seconds("throttle_factor", throttle_factor, allow_zero=False)
        if factor > 1:
            raise ValueError("throttle_factor must be in (0, 1]")
        self.throttle_factor = factor
        self.throttle_cooldown_sec = _validate_seconds(
            "throttle_cooldown_sec", throttle_cooldown_sec
        )
        self._clock = clock
        self._sleep = sleep
        self._async_sleep = async_sleep
        self._lock = threading.Lock()
        now = self._now()
        self._states: dict[str, _KeyState] = {}
        for raw_key, raw_spec in limits.items():
            key = _validate_key(raw_key)
            spec = RateLimitSpec.from_mapping(raw_spec, field=f"limits[{key!r}]")
            self._states[key] = _KeyState(key, spec, now)

    def _now(self) -> float:
        now = self._clock()
        if isinstance(now, bool) or not isinstance(now, (int, float)) or not math.isfinite(now):
            raise ValueError("clock must return a finite number")
        return float(now)

    @property
    def keys(self) -> tuple[str, ...]:
        return tuple(self._states)

    def has_key(self, key: str) -> bool:
        return key in self._states

    def spec(self, key: str) -> RateLimitSpec:
        return self._state(key).spec

    def _state(self, key: str) -> _KeyState:
        try:
            return self._states[key]
        except KeyError:
            raise KeyError(f"unknown rate limit key {key!r}") from None

    # -- admission ---------------------------------------------------------

    def _step(
        self,
        state: _KeyState,
        waiter: _Waiter,
        cost: int,
        deadline: float | None,
        max_wait_sec: float | None,
    ) -> tuple[_Decision, float]:
        """One locked admission step. Returns the decision and ``now``."""

        with self._lock:
            now = self._now()
            if state.queue[0] is waiter:
                decision = state.try_grant(cost, now)
                if decision.granted:
                    state.queue.popleft()
                    state.wake_head()
                    return decision, now
            else:
                decision = _Decision(False, None, "queued")
            waiter.clear()
            if deadline is not None:
                remaining = deadline - now
                over = (
                    remaining <= 0
                    if decision.wait_sec is None
                    else decision.wait_sec > remaining + _EPSILON
                )
                if over:
                    self._abandon(state, waiter)
                    state.wait_exceeded += 1
                    assert max_wait_sec is not None
                    raise RateLimitWaitExceeded(state.key, max_wait_sec, decision.reason)
            return decision, now

    def _abandon(self, state: _KeyState, waiter: _Waiter) -> None:
        was_head = bool(state.queue) and state.queue[0] is waiter
        try:
            state.queue.remove(waiter)
        except ValueError:
            return
        if was_head:
            state.wake_head()

    def _enqueue(self, key: str, tokens: int, max_wait_sec: float | None, waiter: _Waiter):
        state = self._state(key)
        cost = _validate_token_count("tokens", tokens)
        if max_wait_sec is not None:
            max_wait_sec = _validate_seconds("max_wait_sec", max_wait_sec)
        with self._lock:
            start = self._now()
            state.queue.append(waiter)
        deadline = None if max_wait_sec is None else start + max_wait_sec
        return state, cost, max_wait_sec, start, deadline

    def _lease(
        self, state: _KeyState, cost: int, start: float, now: float, reasons: list[str]
    ) -> RateLimitLease:
        wait = max(0.0, now - start)
        with self._lock:
            if wait > 0:
                state.waited += 1
                state.total_wait_sec += wait
        return RateLimitLease(self, state.key, cost, wait, now, tuple(dict.fromkeys(reasons)))

    def acquire(
        self, key: str, tokens: int = 0, *, max_wait_sec: float | None = None
    ) -> RateLimitLease:
        """Block (via the injected ``sleep``) until ``key`` admits a request."""

        waiter = _Waiter()
        state, cost, max_wait_sec, start, deadline = self._enqueue(
            key, tokens, max_wait_sec, waiter
        )
        reasons: list[str] = []
        try:
            while True:
                decision, now = self._step(state, waiter, cost, deadline, max_wait_sec)
                if decision.granted:
                    return self._lease(state, cost, start, now, reasons)
                if decision.reason != "queued":
                    reasons.append(decision.reason)
                if decision.wait_sec is not None:
                    self._sleep(decision.wait_sec)
                else:
                    assert waiter.thread_event is not None
                    timeout = None if deadline is None else max(0.0, deadline - now)
                    waiter.thread_event.wait(timeout)
        except BaseException:
            with self._lock:
                self._abandon(state, waiter)
            raise

    async def acquire_async(
        self, key: str, tokens: int = 0, *, max_wait_sec: float | None = None
    ) -> RateLimitLease:
        """Await (via the injected ``async_sleep``) until ``key`` admits a request."""

        waiter = _Waiter(asyncio.get_running_loop())
        state, cost, max_wait_sec, start, deadline = self._enqueue(
            key, tokens, max_wait_sec, waiter
        )
        reasons: list[str] = []
        try:
            while True:
                decision, now = self._step(state, waiter, cost, deadline, max_wait_sec)
                if decision.granted:
                    return self._lease(state, cost, start, now, reasons)
                if decision.reason != "queued":
                    reasons.append(decision.reason)
                if decision.wait_sec is not None:
                    await self._async_sleep(decision.wait_sec)
                else:
                    assert waiter.async_event is not None
                    if deadline is None:
                        await waiter.async_event.wait()
                    else:
                        try:
                            await asyncio.wait_for(
                                waiter.async_event.wait(), max(0.0, deadline - now)
                            )
                        except asyncio.TimeoutError:
                            pass  # the next step re-checks the deadline
        except BaseException:
            with self._lock:
                self._abandon(state, waiter)
            raise

    @contextmanager
    def limit(
        self, key: str, tokens: int = 0, *, max_wait_sec: float | None = None
    ) -> Iterator[RateLimitLease]:
        lease = self.acquire(key, tokens, max_wait_sec=max_wait_sec)
        try:
            yield lease
        finally:
            lease.release()

    # -- feedback ----------------------------------------------------------

    def _release(self, lease: RateLimitLease) -> None:
        with self._lock:
            state = self._states[lease.key]
            state.in_flight -= 1
            assert state.in_flight >= 0
            state.wake_head()

    def _settle(self, lease: RateLimitLease, actual_tokens: int) -> int:
        adjustment = actual_tokens - lease.reserved_tokens
        with self._lock:
            state = self._states[lease.key]
            state.settled_token_adjustment += adjustment
            if state.tokens is not None and adjustment:
                state.tokens.refill(self._now())
                if adjustment > 0:
                    state.tokens.consume(float(adjustment))
                else:
                    state.tokens.refund(float(-adjustment))
            state.wake_head()
        return adjustment

    def record_rate_limited(self, key: str, retry_after_sec: float | None = None) -> dict[str, Any]:
        """Apply adaptive 429 feedback to ``key`` and return a record of it."""

        state = self._state(key)
        retry_after = (
            None
            if retry_after_sec is None
            else min(_validate_seconds("retry_after_sec", retry_after_sec), MAX_RETRY_AFTER_SEC)
        )
        with self._lock:
            now = self._now()
            state.throttle_events += 1
            if retry_after is not None:
                state.blocked_until = max(state.blocked_until, now + retry_after)
            for bucket in (state.requests, state.tokens):
                if bucket is not None:
                    bucket.throttle(
                        now,
                        retry_after=retry_after,
                        factor=self.throttle_factor,
                        cooldown=self.throttle_cooldown_sec,
                    )
            return {
                "schema": RATE_LIMITER_SCHEMA,
                "key": key,
                "observed_monotonic_sec": now,
                "retry_after_sec": retry_after,
                "mode": "retry_after_pause" if retry_after is not None else "slowed_refill",
                "blocked_until_monotonic_sec": (
                    state.blocked_until if math.isfinite(state.blocked_until) else None
                ),
                "slow_factor": None if retry_after is not None else self.throttle_factor,
                "slow_cooldown_sec": (
                    None if retry_after is not None else self.throttle_cooldown_sec
                ),
            }

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            now = self._now()
            keys = {}
            for key, state in self._states.items():
                keys[key] = {
                    "limits": state.spec.to_record(),
                    "in_flight": state.in_flight,
                    "max_in_flight": state.max_in_flight,
                    "queued": len(state.queue),
                    "granted": state.granted,
                    "waited": state.waited,
                    "total_wait_sec": state.total_wait_sec,
                    "reserved_tokens": state.reserved_tokens,
                    "settled_token_adjustment": state.settled_token_adjustment,
                    "throttle_events": state.throttle_events,
                    "wait_exceeded": state.wait_exceeded,
                    "blocked_until_monotonic_sec": (
                        state.blocked_until if state.blocked_until > now else None
                    ),
                    "requests_bucket": (
                        state.requests.record(now) if state.requests is not None else None
                    ),
                    "tokens_bucket": (
                        state.tokens.record(now) if state.tokens is not None else None
                    ),
                }
            return {"schema": RATE_LIMITER_SCHEMA, "now_monotonic_sec": now, "keys": keys}


def rate_limiter_from_backend_specs(
    specs: Sequence[Mapping[str, object]],
    **limiter_kwargs: Any,
) -> tuple[ProviderRateLimiter | None, list[str | None]]:
    """Build a limiter and per-backend keys from backend spec mappings.

    Each spec names ``type`` and ``model`` and may carry any of
    :data:`RATE_LIMIT_FIELDS`. Backends with the same provider/model share one
    key and must declare identical limits. Backends without limits get key
    ``None``. Returns ``(None, [None, ...])`` when nothing is limited.
    """

    if isinstance(specs, (str, bytes)) or not isinstance(specs, Sequence):
        raise ValueError("backend specs must be a sequence of mappings")
    limits: dict[str, RateLimitSpec] = {}
    keys: list[str | None] = []
    for index, spec in enumerate(specs):
        label = f"backends[{index}]"
        if not isinstance(spec, Mapping):
            raise ValueError(f"{label} must be a mapping")
        limit_spec = RateLimitSpec.from_mapping(
            {name: spec[name] for name in RATE_LIMIT_FIELDS if name in spec},
            field=label,
        )
        if limit_spec.is_unlimited:
            keys.append(None)
            continue
        key = provider_rate_limit_key(spec.get("type"), spec.get("model"))
        existing = limits.get(key)
        if existing is not None and existing != limit_spec:
            raise ValueError(f"{label} declares rate limits that conflict with another {key!r} backend")
        limits[key] = limit_spec
        keys.append(key)
    if not limits:
        return None, keys
    return ProviderRateLimiter(limits, **limiter_kwargs), keys
