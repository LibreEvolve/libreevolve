"""Bounded asyncio proposal sampling on worker-owned LLMs.

``AsyncLLMSamplerController`` runs mutation requests on a fixed set of local
asyncio workers. Each worker owns one LLM object (for example an
``LLMEnsemble``) for its lifetime, so no two concurrent calls ever touch the
same LLM or backend instance. Blocking ``generate`` calls run in a thread via
``asyncio.to_thread``; the controller's own state lives on the event loop.

* Submission is bounded: at most ``queue_capacity`` requests wait for a worker
  and at most ``max_backlog`` finished-or-pending requests wait to be
  collected. :meth:`AsyncLLMSamplerController.submit` awaits capacity instead
  of growing a queue.
* Dispatch is deterministic: request ``n`` (in submission order) goes to
  worker ``n % worker_count``, so scheduler state per worker is reproducible.
* Merge is deterministic: :meth:`AsyncLLMSamplerController.collect` releases
  outcomes strictly in submission order, whatever order workers finish in.
* Rewards are routed to the worker that produced the call and run on that
  worker's queue, serialized with its generation calls.
* Optional ``max_calls_by_role`` limits are reserved globally at submission,
  across all workers, before any provider call starts.
* Interval telemetry records each call's start and finish on an injectable
  monotonic clock and counts overlapping calls exactly. The report's
  ``overlap_verification`` block states whether independent calls overlapped,
  whether they stayed within the worker cap, and how many completions arrived
  out of submission order before being merged back into it.
* Per-request budgets live on :class:`SamplerRequest`, never on the shared LLM
  object: ``max_attempts`` retries ordinary errors from ``generate`` (each
  retry reserves one more role call), ``deadline_sec`` bounds the time since
  the first attempt started, and ``max_queue_wait_sec`` fails a request
  without a provider call if it waited too long for its worker.
* Every finished execution record (including cancelled and expired requests)
  can be handed to an ``execution_record_sink`` callable, for example a JSONL
  writer, in completion order. Sink failures are reported, never hidden.

Boundaries, stated plainly: this is one local process. It is not a
distributed sampler and it does not resume pending work after a restart.
Cancelling a running provider call stops waiting for it only after its thread
returns; provider-side charges for calls already dispatched are not undone.
Deadlines are checked between attempts and when an attempt returns: a running
call is never interrupted, and a response that arrives after its deadline is
discarded as a ``SamplerDeadlineExceeded`` failure (its call record is kept).
The serial loop in ``core/loop.py`` does not use this controller yet.
"""

from __future__ import annotations

import asyncio
from collections import deque
from collections.abc import Awaitable, Callable, Generator, Iterable, Iterator, Mapping, Sequence
from concurrent.futures import CancelledError as FutureCancelledError, ThreadPoolExecutor
from contextvars import ContextVar, copy_context
from copy import deepcopy
from dataclasses import dataclass, field, replace
import math
import time
from typing import Any

from libreevolve.core.async_evaluator import (
    INTERVAL_OVERLAP_SCHEMA,
    MAX_TELEMETRY_RECORDS,
    AsyncOutcomeOrderError,
    interval_overlap_summary,
)


ASYNC_LLM_SAMPLER_CONTROLLER_SCHEMA = "libreevolve.async_llm_sampler_controller.v1"
ASYNC_LLM_SAMPLER_EXECUTION_SCHEMA = "libreevolve.async_llm_sampler_execution.v1"
MAX_ASYNC_LLM_SAMPLER_WORKERS = 64
MAX_ASYNC_LLM_QUEUE_CAPACITY = 4096
MAX_ASYNC_LLM_ATTEMPTS = 8

TERMINATION_COMPLETED = "completed"
TERMINATION_ATTEMPTS_EXHAUSTED = "attempts_exhausted"
TERMINATION_DEADLINE_EXCEEDED = "deadline_exceeded"
TERMINATION_QUEUE_WAIT_EXCEEDED = "queue_wait_exceeded"
TERMINATION_ROLE_BUDGET_EXHAUSTED = "role_call_budget_exhausted"
TERMINATION_CANCELLED_BETWEEN_ATTEMPTS = "cancelled_between_attempts"
TERMINATION_CANCELLED_BEFORE_START = "cancelled_before_start"
TERMINATION_NON_RETRYABLE = "non_retryable_error"

STATUS_SUCCEEDED = "succeeded"
STATUS_FAILED = "failed"
STATUS_CANCELLED = "cancelled"
SAMPLER_STATUSES = (STATUS_CANCELLED, STATUS_FAILED, STATUS_SUCCEEDED)

_in_sampler_backend: ContextVar[object | None] = ContextVar("in_sampler_backend", default=None)


@dataclass(frozen=True)
class _BackendCancellation:
    error: asyncio.CancelledError | FutureCancelledError


def _must_propagate(error: BaseException) -> bool:
    return not isinstance(error, Exception) or isinstance(error, FutureCancelledError)


def _call_backend(owner: object, fn: Callable[[], Any]) -> Any:
    # A cancellation raised in the backend thread is data; cancellation of the
    # asyncio worker itself must still interrupt the await normally.
    token = _in_sampler_backend.set(owner)
    try:
        return fn()
    except (asyncio.CancelledError, FutureCancelledError) as exc:
        return _BackendCancellation(exc)
    except StopIteration as exc:
        # asyncio futures cannot carry StopIteration as an exception.
        raise RuntimeError("sampler backend exhausted an iterator") from exc
    finally:
        _in_sampler_backend.reset(token)


__all__ = [
    "ASYNC_LLM_SAMPLER_CONTROLLER_SCHEMA",
    "ASYNC_LLM_SAMPLER_EXECUTION_SCHEMA",
    "MAX_ASYNC_LLM_ATTEMPTS",
    "MAX_ASYNC_LLM_QUEUE_CAPACITY",
    "MAX_ASYNC_LLM_SAMPLER_WORKERS",
    "AsyncLLMSamplerController",
    "AsyncOutcomeOrderError",
    "SamplerClosed",
    "SamplerDeadlineExceeded",
    "SamplerOutcome",
    "SamplerQueueWaitExceeded",
    "SamplerRequest",
    "SamplerTicket",
    "validate_async_sampler_report",
]


class SamplerClosed(RuntimeError):
    """Raised when work is submitted to a closed sampler controller."""


class SamplerDeadlineExceeded(RuntimeError):
    """Recorded as a request's error when its ``deadline_sec`` ran out."""


class SamplerQueueWaitExceeded(RuntimeError):
    """Recorded when a request waited longer than ``max_queue_wait_sec``."""


def _optional_budget_seconds(name: str, value: object) -> None:
    if value is None:
        return
    if (
        isinstance(value, bool)
        or not isinstance(value, (int, float))
        or not math.isfinite(value)
        or value <= 0
    ):
        raise ValueError(f"SamplerRequest.{name} must be a positive finite number")


@dataclass(frozen=True)
class SamplerRequest:
    """One proposal request; ``request_id`` must be unique per controller.

    ``max_attempts``, ``deadline_sec`` and ``max_queue_wait_sec`` are this
    request's own budgets. They are enforced by the controller and never
    written onto the worker's LLM object.
    """

    request_id: str
    prompt: str
    role: str = "mutation"
    context: Mapping[str, Any] = field(default_factory=dict)
    max_attempts: int = 1
    deadline_sec: float | None = None
    max_queue_wait_sec: float | None = None

    def __post_init__(self) -> None:
        for name in ("request_id", "prompt", "role"):
            value = getattr(self, name)
            if not isinstance(value, str) or not value:
                raise ValueError(f"SamplerRequest.{name} must be non-empty text")
        if not isinstance(self.context, Mapping):
            raise ValueError("SamplerRequest.context must be a mapping")
        if (
            isinstance(self.max_attempts, bool)
            or not isinstance(self.max_attempts, int)
            or not 1 <= self.max_attempts <= MAX_ASYNC_LLM_ATTEMPTS
        ):
            raise ValueError(
                "SamplerRequest.max_attempts must be an integer between 1 and "
                f"{MAX_ASYNC_LLM_ATTEMPTS}"
            )
        _optional_budget_seconds("deadline_sec", self.deadline_sec)
        _optional_budget_seconds("max_queue_wait_sec", self.max_queue_wait_sec)


def _plain_seconds(value: float) -> float:
    return int.__int__(value) if isinstance(value, int) else float.__float__(value)


def _request_telemetry(request: SamplerRequest) -> dict[str, Any]:
    # Scalar subclasses may require extra constructor arguments on deepcopy.
    # Use the built-in values without invoking user conversion or copy hooks.
    deadline = request.deadline_sec
    wait = request.max_queue_wait_sec
    return {
        "request_id": str.__str__(request.request_id),
        "role": str.__str__(request.role),
        "budgets": {
            "max_attempts": int.__int__(request.max_attempts),
            "deadline_sec": None if deadline is None else _plain_seconds(deadline),
            "max_queue_wait_sec": None if wait is None else _plain_seconds(wait),
        },
    }


def _batch_requests(
    requests: Iterable[SamplerRequest],
) -> Generator[SamplerRequest | BaseException, None, None]:
    # Defer even iter(requests) to the producer. Only exhaustion may signal EOF.
    source = iter(requests)
    end = object()
    exhausted = False
    try:
        while True:
            try:
                request = next(source, end)
                if request is end:
                    exhausted = True
                    break
                if not isinstance(request, SamplerRequest):
                    raise ValueError("request must be a SamplerRequest")
            except BaseException as exc:
                # Let the loop cancel queued calls before close() can unblock a worker.
                yield exc
                return
            # GeneratorExit from iterator.close() must bypass the pull handler.
            yield request
    finally:
        # Close even caller-retained iterators, preserving any earlier error.
        try:
            close = getattr(source, "close", None)
            if close is not None:
                close()
        except BaseException:
            if exhausted:
                raise


_PullResult = SamplerRequest | BaseException | None


def _next_request(iterator: Iterator[SamplerRequest | BaseException]) -> _PullResult:
    # Initialization and exhaustion can also fail. Carry those failures to
    # the loop for the same ordered cancellation check as a failed pull.
    try:
        return next(iterator, None)
    except BaseException as exc:
        return exc


@dataclass(frozen=True)
class SamplerTicket:
    sequence: int
    request_id: str
    task_id: str
    worker_id: str


@dataclass(frozen=True)
class SamplerOutcome:
    """A finished request released in submission order by ``collect``."""

    sequence: int
    request: SamplerRequest
    task_id: str
    worker_id: str
    status: str
    response: str | None
    backend_idx: int | None
    call_records: tuple[dict[str, Any], ...]
    mutation_call: dict[str, Any] | None
    error_type: str | None
    merge_order: int | None
    execution: dict[str, Any]
    error: BaseException | None = field(default=None, compare=False, repr=False)

    @property
    def request_id(self) -> str:
        return self.request.request_id


@dataclass
class _Job:
    ticket: SamplerTicket
    request: SamplerRequest
    worker_index: int
    enqueued: float = 0.0
    state: str = "queued"
    outcome: SamplerOutcome | None = None


@dataclass
class _Reward:
    task: dict[str, Any]
    reward: float
    future: asyncio.Future


_STOP = object()


def _positive_int(name: str, value: object, *, maximum: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or not 1 <= value <= maximum:
        raise ValueError(f"{name} must be an integer between 1 and {maximum}")
    return int.__int__(value)


def _validate_role_call_limits(value: object) -> dict[str, int]:
    if value is None:
        return {}
    if not isinstance(value, Mapping):
        raise ValueError("max_calls_by_role must be a mapping")
    normalized: dict[str, int] = {}
    for scope, limit in value.items():
        if not isinstance(scope, str) or not scope:
            raise ValueError("max_calls_by_role keys must be non-empty text")
        if scope.endswith(":*"):
            if not scope[:-2]:
                raise ValueError("max_calls_by_role wildcard scopes require a prefix")
        elif "*" in scope:
            raise ValueError("max_calls_by_role only supports :* suffix wildcards")
        if isinstance(limit, bool) or not isinstance(limit, int) or limit < 1:
            raise ValueError("max_calls_by_role values must be positive integers")
        normalized[str.__str__(scope)] = int.__int__(limit)
    return dict(sorted(normalized.items()))


def _role_scope_matches(scope: str, role: str) -> bool:
    if scope.endswith(":*"):
        return role.startswith(scope[:-1])
    return scope == role


def _llm_call_count(llm: object) -> int | None:
    retention = getattr(llm, "call_history_retention", None)
    if isinstance(retention, Mapping):
        total = retention.get("total_records")
        if isinstance(total, int) and not isinstance(total, bool) and total >= 0:
            return total
    history = getattr(llm, "call_history", None)
    return len(history) if isinstance(history, list) else None


def _llm_call_span(llm: object, start: int | None) -> list[dict[str, Any]]:
    """Return call records the LLM appended since ``start`` total records."""

    if start is None:
        return []
    history = getattr(llm, "call_history", None)
    if not isinstance(history, list):
        return []
    end = _llm_call_count(llm)
    if end is None or end < start:
        return []
    new = end - start
    if new <= 0:
        return []
    return [dict(record) for record in history[-new:] if isinstance(record, Mapping)]


class AsyncLLMSamplerController:
    """Run proposal requests on bounded, worker-owned LLMs; merge in order.

    ``llms`` lists one distinct LLM object per worker. Each must provide
    ``generate(prompt, role=...) -> (text, backend_index)``; ``record_reward``,
    ``call_history``, ``call_history_retention`` and ``set_call_id_namespace``
    are used when present.

    ``execution_record_sink``, when given, receives a copy of every finished
    execution record on the event loop, in completion order. It should be
    quick (for example one JSONL append). If it raises, later records are not
    delivered and the report's ``execution_record_sink`` block and validator
    say so; the sampling itself carries on.
    """

    def __init__(
        self,
        llms: Sequence[object],
        *,
        queue_capacity: int,
        max_backlog: int | None = None,
        max_calls_by_role: Mapping[str, int] | None = None,
        clock: Callable[[], float] = time.monotonic,
        telemetry_limit: int = 200,
        execution_record_sink: Callable[[dict[str, Any]], object] | None = None,
    ) -> None:
        if isinstance(llms, (str, bytes)) or not isinstance(llms, Sequence) or not llms:
            raise ValueError("llms must contain at least one sampler")
        if len(llms) > MAX_ASYNC_LLM_SAMPLER_WORKERS:
            raise ValueError(
                f"llms must contain at most {MAX_ASYNC_LLM_SAMPLER_WORKERS} samplers"
            )
        for index, llm in enumerate(llms):
            if not callable(getattr(llm, "generate", None)):
                raise ValueError(f"llms[{index}] must provide generate()")
        if len({id(llm) for llm in llms}) != len(llms):
            raise ValueError("each async LLM sampler worker must own a distinct LLM")
        backend_owner: dict[int, int] = {}
        for index, llm in enumerate(llms):
            backends = getattr(llm, "backends", None)
            if not isinstance(backends, (list, tuple)):
                continue
            for backend in backends:
                owner = backend_owner.setdefault(id(backend), index)
                if owner != index:
                    raise ValueError(
                        "async LLM sampler workers must not share backend instances"
                    )
        if not callable(clock):
            raise ValueError("clock must be callable")
        if execution_record_sink is not None and not callable(execution_record_sink):
            raise ValueError("execution_record_sink must be callable")
        self._sink = execution_record_sink
        self._sink_delivered = 0
        self._sink_error: str | None = None
        self._llms = list(llms)
        self._worker_count = len(self._llms)
        self._queue_capacity = _positive_int(
            "queue_capacity", queue_capacity, maximum=MAX_ASYNC_LLM_QUEUE_CAPACITY
        )
        if max_backlog is None:
            max_backlog = self._queue_capacity + self._worker_count
        self._max_backlog = _positive_int(
            "max_backlog",
            max_backlog,
            maximum=MAX_ASYNC_LLM_QUEUE_CAPACITY + MAX_ASYNC_LLM_SAMPLER_WORKERS,
        )
        if self._max_backlog < self._worker_count:
            raise ValueError("max_backlog must be at least the worker count")
        self._telemetry_limit = _positive_int(
            "telemetry_limit", telemetry_limit, maximum=MAX_TELEMETRY_RECORDS
        )
        self._max_calls_by_role = _validate_role_call_limits(max_calls_by_role)
        self._clock = lambda: _plain_seconds(clock())
        # Distinct call-id namespaces keep merged call ledgers unambiguous.
        for index, llm in enumerate(self._llms):
            setter = getattr(llm, "set_call_id_namespace", None)
            if callable(setter):
                setter(f"async_sampler_{index:03d}")

        self._condition: asyncio.Condition | None = None
        self._loop: asyncio.AbstractEventLoop | None = None
        self._queues: list[asyncio.Queue[object]] = []
        self._workers: list[asyncio.Task[None]] = []
        self._started = False
        self._closing = False
        self._closed = False
        self._cancel_pending = False
        self._batch_owner: asyncio.Task[Any] | None = None
        self._batch_collect_ready = False
        self._dispatcher_head: int | None = None
        self._pending_submissions = 0

        self._jobs: dict[int, _Job] = {}
        self._request_ids: set[str] = set()
        self._next_sequence = 0
        self._next_merge = 0
        self._queued = 0
        self._running = 0
        self._max_running = 0
        self._max_queue_depth = 0
        self._overlap_pairs = 0
        self._backpressure_waits = 0
        self._role_calls: dict[str, int] = {}
        self._status_counts = {status: 0 for status in SAMPLER_STATUSES}
        self._termination_counts: dict[str, int] = {}
        self._attempt_count = 0
        self._retry_count = 0
        self._completion_order: list[int] = []
        self._merge_records: deque[dict[str, Any]] = deque(maxlen=self._telemetry_limit)
        self._task_records: deque[dict[str, Any]] = deque(maxlen=self._telemetry_limit)
        self._merge_count = 0
        self._tasks: dict[str, dict[str, Any]] = {}
        self._reward_count = 0
        self._worker_records = [
            {
                "worker_id": f"llm_sampler:local:{index:03d}",
                "ownership": "dedicated_llm",
                "lifecycle_status": "not_started",
                "completed_count": 0,
                "failed_count": 0,
                "rewarded_count": 0,
            }
            for index in range(self._worker_count)
        ]
        self._close_error: str | None = None

    # ---------------------------------------------------------------- lifecycle

    async def start(self) -> None:
        loop = asyncio.get_running_loop()
        if self._closing or self._closed:
            raise SamplerClosed("async LLM sampler controller is closed")
        if self._started:
            if loop is not self._loop:
                raise RuntimeError("async LLM sampler controller is bound to another loop")
            return
        self._started = True
        self._loop = loop
        self._condition = asyncio.Condition()
        self._queues = [asyncio.Queue() for _ in range(self._worker_count)]
        self._workers = [
            asyncio.create_task(
                self._worker(index), name=f"async_llm_sampler_worker_{index:03d}"
            )
            for index in range(self._worker_count)
        ]
        for record in self._worker_records:
            record["lifecycle_status"] = "running"

    async def __aenter__(self) -> "AsyncLLMSamplerController":
        await self.start()
        return self

    async def __aexit__(self, exc_type, exc, tb) -> None:
        if exc_type is None:
            await self.aclose()
            return
        # Preserve the original exception even if shutdown fails.
        try:
            await self.aclose(cancel_pending=True)
        except Exception as close_exc:  # noqa: BLE001 - recorded, not raised
            self._close_error = f"{type(close_exc).__name__}: {close_exc}"

    async def aclose(self, *, cancel_pending: bool = False) -> dict[str, Any]:
        """Stop accepting work, drain the workers and return the final report.

        With ``cancel_pending`` queued requests become ``cancelled`` outcomes
        without calling their LLM; running calls are still awaited because
        their threads cannot be interrupted. Uncollected outcomes remain
        collectable after close.
        """

        if self._closed:
            return self.snapshot()
        self._closing = True
        if not self._started:
            self._closed = True
            for record in self._worker_records:
                record["lifecycle_status"] = "stopped"
            return self.snapshot()
        condition = self._condition
        assert condition is not None
        async with condition:
            if cancel_pending:
                self._cancel_queued()
            condition.notify_all()
        for queue in self._queues:
            queue.put_nowait(_STOP)
        await asyncio.gather(*self._workers)
        self._closed = True
        async with condition:
            condition.notify_all()
        return self.snapshot()

    # --------------------------------------------------------------- submission

    def remaining_role_call_capacity(self, role: str) -> int | None:
        """Calls left for ``role`` under ``max_calls_by_role``; None if unlimited."""

        if not isinstance(role, str) or not role:
            raise ValueError("role must be non-empty text")
        remaining = [
            limit
            - sum(
                count
                for called_role, count in self._role_calls.items()
                if _role_scope_matches(scope, called_role)
            )
            for scope, limit in self._max_calls_by_role.items()
            if _role_scope_matches(scope, role)
        ]
        return max(0, min(remaining)) if remaining else None

    async def submit(self, request: SamplerRequest) -> SamplerTicket:
        """Queue ``request``; await while the queue or uncollected backlog is full.

        The role call is reserved before waiting, so concurrent submitters can
        never overshoot ``max_calls_by_role``; a cancelled wait releases it.
        """

        if not isinstance(request, SamplerRequest):
            raise ValueError("request must be a SamplerRequest")
        await self.start()
        condition = self._condition
        assert condition is not None
        async with condition:
            self._check_open()
            if (
                self._batch_owner is not None
                and asyncio.current_task() is not self._batch_owner
            ):
                raise RuntimeError("sampler batch is active")
            if request.request_id in self._request_ids:
                raise ValueError(f"duplicate request_id {request.request_id!r}")
            remaining = self.remaining_role_call_capacity(request.role)
            if remaining is not None and remaining <= 0:
                raise RuntimeError(
                    f"LLM call budget exhausted before {request.role}: "
                    "async sampler max_calls_by_role"
                )
            self._request_ids.add(request.request_id)
            self._role_calls[request.role] = self._role_calls.get(request.role, 0) + 1
            waited = False
            self._pending_submissions += 1
            try:
                while not (
                    self._queued < self._queue_capacity
                    and self._outstanding() < self._max_backlog
                ):
                    waited = True
                    await condition.wait()
                    self._check_open()
            except BaseException:
                self._request_ids.discard(request.request_id)
                retained = self._role_calls[request.role] - 1
                if retained:
                    self._role_calls[request.role] = retained
                else:
                    del self._role_calls[request.role]
                raise
            finally:
                self._pending_submissions -= 1
            sequence = self._next_sequence
            self._next_sequence += 1
            worker_index = sequence % self._worker_count
            ticket = SamplerTicket(
                sequence=sequence,
                request_id=request.request_id,
                task_id=f"llm_sampler_call:{sequence:08d}",
                worker_id=self._worker_records[worker_index]["worker_id"],
            )
            job = _Job(
                ticket=ticket,
                request=request,
                worker_index=worker_index,
                enqueued=self._clock(),
            )
            self._jobs[sequence] = job
            self._queued += 1
            self._max_queue_depth = max(self._max_queue_depth, self._queued)
            if waited:
                self._backpressure_waits += 1
            self._queues[worker_index].put_nowait(job)
            condition.notify_all()
            return ticket

    def _check_open(self) -> None:
        if self._closing or self._closed:
            raise SamplerClosed("async LLM sampler controller is closed")

    def _outstanding(self) -> int:
        return self._next_sequence - self._next_merge

    # ------------------------------------------------------------------ workers

    async def _worker(self, index: int) -> None:
        queue = self._queues[index]
        llm = self._llms[index]
        record = self._worker_records[index]
        condition = self._condition
        assert condition is not None
        while True:
            item = await queue.get()
            if item is _STOP:
                break
            if isinstance(item, _Reward):
                await self._run_reward(llm, item, record)
                continue
            assert isinstance(item, _Job)
            if item.state != "queued":  # cancelled while waiting
                continue
            request = item.request
            async with condition:
                picked = self._clock()
                queue_wait = picked - item.enqueued
                if (
                    request.max_queue_wait_sec is not None
                    and queue_wait > request.max_queue_wait_sec
                ):
                    self._queued -= 1
                    error = SamplerQueueWaitExceeded(
                        f"request {request.request_id!r} waited {queue_wait:g}s for a "
                        f"worker; max_queue_wait_sec is {request.max_queue_wait_sec:g}"
                    )
                    self._finish(
                        item,
                        started=None,
                        finished=None,
                        response=None,
                        backend_idx=None,
                        call_records=[],
                        error=error,
                        attempts=[],
                        queue_wait=queue_wait,
                        termination=TERMINATION_QUEUE_WAIT_EXCEEDED,
                    )
                    record["completed_count"] += 1
                    record["failed_count"] += 1
                    condition.notify_all()
                    continue
                item.state = "running"
                self._queued -= 1
                self._overlap_pairs += self._running
                self._running += 1
                self._max_running = max(self._max_running, self._running)
                started = self._clock()
                condition.notify_all()
            response = backend_idx = None
            error: BaseException | None = None
            attempts: list[dict[str, Any]] = []
            call_records: list[dict[str, Any]] = []
            termination = TERMINATION_NON_RETRYABLE
            try:
                call_start = _llm_call_count(llm)
            except BaseException as exc:  # metadata access is synchronous
                error = exc
            else:
                response, backend_idx, error, attempts, termination = await self._attempt_calls(
                    llm, item, started
                )
                try:
                    call_records = _llm_call_span(llm, call_start)
                except BaseException as exc:  # metadata errors must finish the job too
                    if error is None or (_must_propagate(exc) and not _must_propagate(error)):
                        error = exc
                        termination = TERMINATION_NON_RETRYABLE
                    response = backend_idx = None
            finished = self._clock()
            async with condition:
                self._running -= 1
                self._finish(
                    item,
                    started=started,
                    finished=finished,
                    response=response,
                    backend_idx=backend_idx,
                    call_records=call_records,
                    error=error,
                    attempts=attempts,
                    queue_wait=queue_wait,
                    termination=termination,
                )
                record["completed_count"] += 1
                if error is not None:
                    record["failed_count"] += 1
                condition.notify_all()
        record["lifecycle_status"] = "stopped"

    async def _attempt_calls(
        self, llm: object, job: _Job, started: float
    ) -> tuple[str | None, int | None, BaseException | None, list[dict[str, Any]], str]:
        """Run up to ``max_attempts`` calls for ``job`` on its worker's LLM.

        Cancellations bypass retries. Each retry first reserves one
        more call for the request's role under the controller lock, so retries
        never overshoot ``max_calls_by_role``. The deadline is measured from
        ``started`` on the controller clock.
        """

        request = job.request

        def generate() -> tuple[str, int]:
            value = llm.generate(request.prompt, role=request.role)
            invalid = "LLM generate must return (text, backend_index)"
            if not isinstance(value, tuple) or len(value) != 2:
                raise TypeError(invalid)
            text, index = value
            if not isinstance(text, str) or isinstance(index, bool) or not isinstance(index, int):
                raise TypeError(invalid)
            return text, index

        condition = self._condition
        assert condition is not None
        attempts: list[dict[str, Any]] = []
        error: BaseException | None = None
        while True:
            attempt_started = self._clock()
            if attempts:
                stop: str | None = None
                if (
                    request.deadline_sec is not None
                    and attempt_started - started >= request.deadline_sec
                ):
                    stop = TERMINATION_DEADLINE_EXCEEDED
                else:
                    async with condition:
                        if self._cancel_pending:
                            stop = TERMINATION_CANCELLED_BETWEEN_ATTEMPTS
                        else:
                            remaining = self.remaining_role_call_capacity(request.role)
                            if remaining is not None and remaining <= 0:
                                stop = TERMINATION_ROLE_BUDGET_EXHAUSTED
                            else:
                                self._role_calls[request.role] = (
                                    self._role_calls.get(request.role, 0) + 1
                                )
                                self._retry_count += 1
                if stop is not None:
                    if stop == TERMINATION_DEADLINE_EXCEEDED:
                        deadline_error = SamplerDeadlineExceeded(
                            f"request {request.request_id!r} exceeded deadline_sec "
                            f"{request.deadline_sec:g} before attempt {len(attempts) + 1}"
                        )
                        deadline_error.__cause__ = error
                        error = deadline_error
                    return None, None, error, attempts, stop
            self._attempt_count += 1
            attempt_error: BaseException | None = None
            response: str | None = None
            backend_idx: int | None = None
            try:
                value = await asyncio.to_thread(_call_backend, self, generate)
                if isinstance(value, _BackendCancellation):
                    attempt_error = value.error
                else:
                    response, backend_idx = value
            except asyncio.CancelledError:
                raise
            except BaseException as exc:  # recorded; non-Exception re-raised by collect
                attempt_error = exc
            attempt_finished = self._clock()
            attempts.append(
                {
                    "attempt": len(attempts) + 1,
                    "started_monotonic_sec": attempt_started,
                    "finished_monotonic_sec": attempt_finished,
                    "error_type": (
                        None if attempt_error is None else str.__str__(type(attempt_error).__name__)
                    ),
                }
            )
            if attempt_error is not None and _must_propagate(attempt_error):
                return None, None, attempt_error, attempts, TERMINATION_NON_RETRYABLE
            elapsed = attempt_finished - started
            if request.deadline_sec is not None and elapsed > request.deadline_sec:
                deadline_error = SamplerDeadlineExceeded(
                    f"request {request.request_id!r} attempt {len(attempts)} returned "
                    f"after {elapsed:g}s; deadline_sec is {request.deadline_sec:g}"
                )
                deadline_error.__cause__ = attempt_error
                return None, None, deadline_error, attempts, TERMINATION_DEADLINE_EXCEEDED
            if attempt_error is None:
                return response, backend_idx, None, attempts, TERMINATION_COMPLETED
            error = attempt_error
            if len(attempts) >= request.max_attempts:
                return None, None, error, attempts, TERMINATION_ATTEMPTS_EXHAUSTED

    def _deliver(self, execution: dict[str, Any]) -> None:
        if self._sink is None or self._sink_error is not None:
            return
        try:
            self._sink(deepcopy(execution))
        except Exception as exc:  # noqa: BLE001 - reported in the snapshot
            self._sink_error = f"{type(exc).__name__}: {exc}"
            return
        self._sink_delivered += 1

    def _finish(
        self,
        job: _Job,
        *,
        started: float | None,
        finished: float | None,
        response: str | None,
        backend_idx: int | None,
        call_records: list[dict[str, Any]],
        error: BaseException | None,
        attempts: list[dict[str, Any]],
        queue_wait: float,
        termination: str,
    ) -> None:
        status = STATUS_SUCCEEDED if error is None else STATUS_FAILED
        mutation_call = dict(call_records[-1]) if call_records else None
        request = job.request
        execution = {
            "schema": ASYNC_LLM_SAMPLER_EXECUTION_SCHEMA,
            "task_id": job.ticket.task_id,
            **_request_telemetry(request),
            "submission_order": job.ticket.sequence,
            "completion_order": len(self._completion_order),
            "worker_id": job.ticket.worker_id,
            "status": status,
            "termination_reason": termination,
            "enqueued_monotonic_sec": job.enqueued,
            "queue_wait_sec": queue_wait,
            "started_monotonic_sec": started,
            "finished_monotonic_sec": finished,
            "attempt_count": len(attempts),
            "attempts": [dict(attempt) for attempt in attempts],
            "call_record_count": len(call_records),
            "error_type": None if error is None else str.__str__(type(error).__name__),
        }
        self._completion_order.append(job.ticket.sequence)
        self._task_records.append(deepcopy(execution))
        self._termination_counts[termination] = self._termination_counts.get(termination, 0) + 1
        job.state = status
        job.outcome = SamplerOutcome(
            sequence=job.ticket.sequence,
            request=request,
            task_id=job.ticket.task_id,
            worker_id=job.ticket.worker_id,
            status=status,
            response=response,
            backend_idx=backend_idx,
            call_records=tuple(call_records),
            mutation_call=mutation_call,
            error_type=execution["error_type"],
            merge_order=None,
            execution=execution,
            error=error,
        )
        if error is not None and _must_propagate(error):
            self._batch_collect_ready = True
        self._status_counts[status] += 1
        if status == STATUS_SUCCEEDED:
            call_id = mutation_call.get("id") if mutation_call else None
            self._tasks[job.ticket.task_id] = {
                "worker_index": job.worker_index,
                "backend_idx": int.__int__(backend_idx) if backend_idx is not None else None,
                "call_id": str.__str__(call_id) if isinstance(call_id, str) else call_id,
                "merged": False,
                "rewarded": False,
            }
        self._deliver(execution)

        # The dispatcher may be waiting for input. Advance the completed
        # prefix here, under the condition, before any worker takes more work.
        while self._dispatcher_head is not None:
            head = self._jobs.get(self._dispatcher_head)
            if head is None or head.outcome is None:
                break
            failure = head.outcome.error
            if failure is not None and _must_propagate(failure):
                self._dispatcher_head = None
                self._cancel_queued()
                break
            self._dispatcher_head += 1

    def _cancel_queued(self) -> None:
        self._cancel_pending = True
        for job in self._jobs.values():
            if job.state == "queued":
                self._finish_cancelled(job)

    def _finish_cancelled(self, job: _Job) -> None:
        self._queued -= 1
        job.state = STATUS_CANCELLED
        request = job.request
        execution = {
            "schema": ASYNC_LLM_SAMPLER_EXECUTION_SCHEMA,
            "task_id": job.ticket.task_id,
            **_request_telemetry(request),
            "submission_order": job.ticket.sequence,
            "completion_order": None,
            "worker_id": job.ticket.worker_id,
            "status": STATUS_CANCELLED,
            "termination_reason": TERMINATION_CANCELLED_BEFORE_START,
            "enqueued_monotonic_sec": job.enqueued,
            "queue_wait_sec": None,
            "started_monotonic_sec": None,
            "finished_monotonic_sec": None,
            "attempt_count": 0,
            "attempts": [],
            "call_record_count": 0,
            "error_type": None,
        }
        self._task_records.append(deepcopy(execution))
        self._termination_counts[TERMINATION_CANCELLED_BEFORE_START] = (
            self._termination_counts.get(TERMINATION_CANCELLED_BEFORE_START, 0) + 1
        )
        job.outcome = SamplerOutcome(
            sequence=job.ticket.sequence,
            request=job.request,
            task_id=job.ticket.task_id,
            worker_id=job.ticket.worker_id,
            status=STATUS_CANCELLED,
            response=None,
            backend_idx=None,
            call_records=(),
            mutation_call=None,
            error_type=None,
            merge_order=None,
            execution=execution,
        )
        self._status_counts[STATUS_CANCELLED] += 1
        self._deliver(execution)

    # -------------------------------------------------------------------- merge

    async def collect(self, *, wait: bool = False) -> list[SamplerOutcome]:
        """Release finished outcomes in submission order.

        Only the contiguous prefix of finished requests is released; a slow
        early request holds back later ones. With ``wait`` the call waits until
        at least one outcome is released or nothing is outstanding. Backend
        cancellations and other exceptions outside the ``Exception`` hierarchy
        are re-raised unchanged when their outcome is reached.
        """

        if not self._started:
            return []
        condition = self._condition
        assert condition is not None
        released: list[SamplerOutcome] = []
        async with condition:
            while True:
                if (
                    self._batch_owner is not None
                    and asyncio.current_task() is not self._batch_owner
                ):
                    raise RuntimeError("sampler batch is active")
                job = self._jobs.get(self._next_merge)
                if job is not None and job.outcome is not None:
                    error = job.outcome.error
                    if error is not None and _must_propagate(error):
                        if released:
                            break  # return what was merged; the next call raises
                        self._merge_head(job)
                        condition.notify_all()
                        raise error
                    released.append(self._merge_head(job))
                    continue
                if released or not wait or self._outstanding() == 0:
                    break
                await condition.wait()
            condition.notify_all()
        return released

    def _merge_head(self, job: _Job) -> SamplerOutcome:
        assert job.outcome is not None
        expected = self._next_merge
        outcome_identity = (
            job.ticket.sequence,
            job.outcome.sequence,
            job.outcome.task_id,
            job.outcome.request_id,
            job.outcome.execution.get("request_id"),
        )
        if outcome_identity != (
            expected,
            expected,
            job.ticket.task_id,
            job.ticket.request_id,
            job.ticket.request_id,
        ) or job.outcome.request is not job.request:
            raise AsyncOutcomeOrderError(
                f"outcome at merge position {expected} does not match the request "
                "submitted under that sequence"
            )
        merge_order = self._merge_count
        self._merge_count += 1
        self._next_merge += 1
        del self._jobs[job.ticket.sequence]
        outcome = replace(job.outcome, merge_order=merge_order)
        task = self._tasks.get(job.ticket.task_id)
        if task is not None:
            task["merged"] = True
        self._merge_records.append(
            {
                "merge_order": merge_order,
                "submission_order": job.ticket.sequence,
                "task_id": job.ticket.task_id,
                "request_id": str.__str__(job.ticket.request_id),
                "status": outcome.status,
            }
        )
        return outcome

    async def sample_all(self, requests: Iterable[SamplerRequest]) -> list[SamplerOutcome]:
        """Submit ``requests`` with backpressure; return outcomes in submission order.

        A dedicated thread advances the finite iterable only when there is room.
        Cancellation cannot interrupt a running ``next()``. The returned list
        retains every outcome and its request. Concurrent close allows a
        fully submitted batch to finish. A further request raises SamplerClosed.

        Start with no uncollected work or submissions waiting for capacity.
        While active, other batches, submissions and collectors are rejected.
        If iteration or submission fails or the batch is cancelled, unmerged
        outcomes remain collectable with :meth:`collect`.
        """

        loop = asyncio.get_running_loop()
        iterator = _batch_requests(requests)
        # A blocking iterator must not occupy the executor needed by generate.
        producer = ThreadPoolExecutor(max_workers=1)
        context = copy_context()
        pending: asyncio.Future[_PullResult] | None = None

        def pull() -> asyncio.Future[_PullResult]:
            nonlocal pending
            pending = loop.run_in_executor(producer, context.run, _next_request, iterator)
            return pending

        try:
            return await self._sample_all(pull)
        finally:
            # Serialize cleanup behind any running next(), even if the loop
            # exits before it returns. Cancellation must not wait for input.
            try:
                if pending is not None:
                    cleanup = producer.submit(context.run, iterator.close)
                    if not pending.cancelled():
                        await asyncio.shield(asyncio.wrap_future(cleanup))
            finally:
                # A failed batch's unmerged outcomes belong to its caller
                # until cleanup finishes. Rejected batches never owned them.
                if self._batch_owner is asyncio.current_task():
                    self._batch_owner = None
                producer.shutdown(wait=False)

    async def _sample_all(
        self,
        pull: Callable[[], Awaitable[_PullResult]],
        *,
        dispatcher_owned: bool = False,
    ) -> list[SamplerOutcome]:
        """Ask for one request per free slot, with None marking exhaustion."""
        await self.start()
        condition = self._condition
        assert condition is not None
        async with condition:
            self._check_open()
            if self._batch_owner is not None:
                raise RuntimeError("sampler batch is active")
            if self._outstanding() or self._pending_submissions:
                raise RuntimeError("sampler has outstanding work or submissions")
            self._batch_owner = asyncio.current_task()
            # Standalone callers can recover unmerged results after submission
            # errors. A dispatcher closes on error, so merge eagerly there.
            self._batch_collect_ready = dispatcher_owned
            if dispatcher_owned:
                self._dispatcher_head = self._next_merge

        outcomes: list[SamplerOutcome] = []

        async def collect_ready() -> None:
            # collect() returns a successful prefix before raising a subsequent
            # cancellation. Revisit the head before allowing another submission.
            while self._batch_collect_ready:
                head = self._jobs.get(self._next_merge)
                if head is None or head.outcome is None:
                    break
                outcomes.extend(await self.collect())

        try:
            while True:
                # Only this task can submit or collect during the batch. Once
                # capacity is available it stays available while pull runs.
                waited = self._outstanding() >= self._max_backlog
                if waited:
                    outcomes.extend(await self.collect(wait=True))
                async with condition:
                    while self._queued >= self._queue_capacity:
                        waited = True
                        await condition.wait()
                    if dispatcher_owned and self._closing:
                        break
                await collect_ready()
                request = await pull()
                await collect_ready()
                if isinstance(request, BaseException):
                    raise request
                if request is None or (dispatcher_owned and self._closing):
                    break
                # Standalone batches check exhaustion even during close.
                # Only submit() needs an open controller for another item.
                await self.submit(request)
                if waited:
                    self._backpressure_waits += 1
            while self._outstanding():
                outcomes.extend(await self.collect(wait=True))
            return outcomes
        except BaseException:
            if dispatcher_owned:
                # The caller closes the iterator before starting shutdown.
                # Stop queued calls before that cleanup can release a worker.
                async with condition:
                    self._cancel_queued()
                    condition.notify_all()
            raise
        finally:
            if dispatcher_owned:
                self._batch_owner = None
                self._dispatcher_head = None

    # ------------------------------------------------------------------ rewards

    async def record_reward(self, task_id: str, reward: float) -> dict | None:
        """Reward a merged, successful call on the worker that produced it.

        The reward runs on that worker's queue, after any generation already
        queued for it, so ``record_reward`` never races ``generate`` on one LLM.
        Returns the LLM's reward event, or None if it has no ``record_reward``.
        """

        if not isinstance(task_id, str) or not task_id:
            raise ValueError("reward task_id must be non-empty text")
        if self._closing or self._closed or not self._started:
            raise SamplerClosed("async LLM sampler controller is not running")
        task = self._tasks.get(task_id)
        if task is None:
            raise ValueError(f"unknown or unsuccessful sampler task {task_id!r}")
        if not task["merged"]:
            raise ValueError(f"sampler task {task_id!r} has not been merged yet")
        if task["rewarded"]:
            raise ValueError(f"sampler task {task_id!r} is already rewarded")
        task["rewarded"] = True
        assert self._loop is not None
        future: asyncio.Future = self._loop.create_future()
        self._queues[task["worker_index"]].put_nowait(
            _Reward(task=deepcopy(task), reward=reward, future=future)
        )
        try:
            return await future
        except BaseException:
            task["rewarded"] = False
            raise

    async def _run_reward(self, llm: object, item: _Reward, record: dict[str, Any]) -> None:
        def reward() -> dict | None:
            recorder = getattr(llm, "record_reward", None)
            if not callable(recorder):
                return None
            event = recorder(item.task["backend_idx"], item.reward, item.task["call_id"])
            return dict(event) if isinstance(event, Mapping) else None

        try:
            event = await asyncio.to_thread(_call_backend, self, reward)
            if isinstance(event, _BackendCancellation):
                if not item.future.done():
                    item.future.set_exception(event.error)
                return
        except asyncio.CancelledError:
            if not item.future.done():
                item.future.cancel()
            raise
        except BaseException as exc:
            if not item.future.done():
                item.future.set_exception(exc)
            return
        self._reward_count += 1
        record["rewarded_count"] += 1
        if not item.future.done():
            item.future.set_result(event)

    # ---------------------------------------------------------------- telemetry

    def snapshot(self) -> dict[str, Any]:
        records = sorted(
            (deepcopy(record) for record in self._task_records),
            key=lambda record: record["submission_order"],
        )
        intervals = [
            (record["started_monotonic_sec"], record["finished_monotonic_sec"])
            for record in records
            if record["started_monotonic_sec"] is not None
        ]
        finished = sum(self._status_counts.values())
        overlap = interval_overlap_summary(intervals)
        in_order = sorted(self._completion_order)
        out_of_order = sum(
            1
            for sequence, expected in zip(self._completion_order, in_order)
            if sequence != expected
        )
        report: dict[str, Any] = {
            "schema": ASYNC_LLM_SAMPLER_CONTROLLER_SCHEMA,
            "status": (
                "terminal_async_llm_sampler_controller_drained"
                if self._closed
                else "async_llm_sampler_controller_running"
            ),
            "controller_model": "single_process_asyncio_worker_owned_llms",
            "distributed": False,
            "pending_work_resume": False,
            "worker_count": self._worker_count,
            "worker_records": [dict(record) for record in self._worker_records],
            "queue": {
                "capacity": self._queue_capacity,
                "max_backlog": self._max_backlog,
                "dispatch_policy": "submission_order_modulo_worker_count",
                "backpressure_policy": "submitter_awaits_bounded_capacity",
                "queued_count": self._queued,
                "max_observed_depth": self._max_queue_depth,
                "backpressure_wait_count": self._backpressure_waits,
            },
            "submitted_count": self._next_sequence,
            "finished_count": finished,
            "status_counts": dict(self._status_counts),
            "running_count": self._running,
            "max_running_observed": self._max_running,
            "overlapping_pair_count": self._overlap_pairs,
            "merge_count": self._merge_count,
            "uncollected_count": self._outstanding(),
            "reward_count": self._reward_count,
            "deterministic_merge_policy": "increasing_submission_order",
            "completion_order": list(self._completion_order),
            "role_call_limits": {
                "configured": dict(self._max_calls_by_role),
                "reserved_calls_by_role": {
                    str.__str__(role): count for role, count in sorted(self._role_calls.items())
                },
            },
            "task_record_limit": self._telemetry_limit,
            "task_records": records,
            "task_records_truncated": finished > len(records),
            "merge_records": [deepcopy(row) for row in self._merge_records],
            "merge_records_truncated": self._merge_count > len(self._merge_records),
            "interval_overlap": overlap,
            "overlap_verification": {
                "worker_cap": self._worker_count,
                "max_running_observed": self._max_running,
                "interval_max_concurrency": overlap["max_concurrency"],
                "overlap_observed": overlap["max_concurrency"] > 1,
                "within_worker_cap": (
                    self._max_running <= self._worker_count
                    and overlap["max_concurrency"] <= self._worker_count
                ),
                "out_of_order_completion_count": out_of_order,
                "merged_in_submission_order": all(
                    row["merge_order"] == row["submission_order"]
                    for row in self._merge_records
                ),
            },
            "attempts": {
                "provider_attempt_count": self._attempt_count,
                "retry_count": self._retry_count,
                "budget_owner": "sampler_request",
                "llm_attributes_mutated": False,
            },
            "termination_counts": dict(sorted(self._termination_counts.items())),
            "execution_record_sink": {
                "configured": self._sink is not None,
                "delivered_count": self._sink_delivered,
                "error": self._sink_error,
            },
            "close_error": self._close_error,
        }
        report["validation"] = validate_async_sampler_report(report)
        return report


# --------------------------------------------------------------------- validator


def _count(value: object) -> int | None:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        return None
    return value


def validate_async_sampler_report(report: object) -> dict[str, Any]:
    """Check a terminal sampler report for drift, overclaims and order breaks."""

    issues: list[dict[str, str]] = []

    def issue(code: str, message: str) -> None:
        issues.append({"code": code, "message": message})

    if not isinstance(report, Mapping):
        issue("invalid_report", "report must be a mapping")
        return {"schema": ASYNC_LLM_SAMPLER_CONTROLLER_SCHEMA, "ok": False, "issues": issues}
    if report.get("schema") != ASYNC_LLM_SAMPLER_CONTROLLER_SCHEMA:
        issue("invalid_schema", "unsupported schema")
    if report.get("status") != "terminal_async_llm_sampler_controller_drained":
        issue("not_terminal", "validated reports must be closed and drained")
    if report.get("distributed") is not False:
        issue("distributed_overclaim", "sampling runs in one local process")
    if report.get("pending_work_resume") is not False:
        issue("resume_overclaim", "pending work is not resumable")

    workers = _count(report.get("worker_count"))
    worker_records = report.get("worker_records")
    if not workers or not isinstance(worker_records, list):
        issue("invalid_workers", "worker records are invalid")
    else:
        if len(worker_records) != workers:
            issue("worker_count_mismatch", "worker records drifted from worker_count")
        for worker in worker_records:
            if not isinstance(worker, Mapping) or worker.get("lifecycle_status") != "stopped":
                issue("worker_not_stopped", "all workers must be stopped")
                break

    queue = report.get("queue")
    capacity = _count(queue.get("capacity")) if isinstance(queue, Mapping) else None
    if not capacity or not isinstance(queue, Mapping):
        issue("invalid_queue", "queue record is invalid")
    else:
        if queue.get("queued_count") != 0:
            issue("queue_not_drained", "terminal queue must be empty")
        if (_count(queue.get("max_observed_depth")) or 0) > capacity:
            issue("queue_bound_exceeded", "queue depth exceeded its capacity")

    submitted = _count(report.get("submitted_count"))
    finished = _count(report.get("finished_count"))
    counts = report.get("status_counts")
    if (
        submitted is None
        or finished is None
        or not isinstance(counts, Mapping)
        or any(_count(value) is None for value in counts.values())
    ):
        issue("invalid_counts", "sampler counts are invalid")
    elif submitted != finished or sum(counts.values()) != finished:
        issue("count_mismatch", "sampler counts do not reconcile")
    if report.get("running_count") != 0:
        issue("work_still_running", "terminal reports have no running calls")

    max_running = _count(report.get("max_running_observed"))
    if max_running is None or (workers and max_running > workers):
        issue("worker_bound_exceeded", "more calls ran than workers exist")
    overlap = report.get("interval_overlap")
    if not isinstance(overlap, Mapping) or overlap.get("schema") != INTERVAL_OVERLAP_SCHEMA:
        issue("invalid_interval_overlap", "interval overlap summary is missing")
    elif workers and (_count(overlap.get("max_concurrency")) or 0) > workers:
        issue("worker_bound_exceeded", "intervals overlap beyond the worker count")

    merge_count = _count(report.get("merge_count"))
    uncollected = _count(report.get("uncollected_count"))
    limit = _count(report.get("task_record_limit"))
    truncated = report.get("merge_records_truncated")
    if merge_count is None or uncollected is None:
        issue(
            "invalid_merge_counts", "merge and uncollected counts must be nonnegative integers"
        )
    elif submitted is not None and merge_count + uncollected != submitted:
        issue(
            "merge_count_mismatch",
            "merged and uncollected counts must reconcile with submissions",
        )
    if not limit or limit > MAX_TELEMETRY_RECORDS:
        issue("invalid_record_limit", "task record limit must be a positive bounded integer")
    if not isinstance(truncated, bool):
        issue("invalid_merge_truncation", "merge truncation flag must be boolean")

    merges = report.get("merge_records")
    if not isinstance(merges, list):
        issue("invalid_merges", "merge records are invalid")
    else:
        if merge_count is not None and limit:
            retained = min(merge_count, limit)
            if len(merges) != retained or truncated is not (merge_count > retained):
                issue(
                    "merge_records_mismatch",
                    "retained merges and truncation must match the count and limit",
                )
        start = merge_count - len(merges) if merge_count is not None else 0
        if any(
            not isinstance(row, Mapping)
            or _count(row.get("merge_order")) != start + index
            or _count(row.get("submission_order")) != start + index
            for index, row in enumerate(merges)
        ):
            issue(
                "nondeterministic_merge_order",
                "merges must follow increasing, gap-free submission order",
            )

    def identity(record: Mapping, label: str) -> tuple[int, str, str] | None:
        sequence = _count(record.get("submission_order"))
        request_id = record.get("request_id")
        task_id = record.get("task_id")
        if (
            sequence is None
            or not isinstance(request_id, str)
            or not request_id
            or not isinstance(task_id, str)
            or not task_id
        ):
            issue("invalid_record_identity", f"{label} has invalid identifiers")
            return None
        return sequence, request_id, task_id

    records = report.get("task_records")
    by_sequence: dict[int, tuple[str, str]] = {}
    if not isinstance(records, list):
        issue("invalid_task_records", "task records are invalid")
    else:
        request_ids: set[str] = set()
        for index, record in enumerate(records):
            if not isinstance(record, Mapping):
                issue("invalid_task_record", f"task record {index} is invalid")
                continue
            started = record.get("started_monotonic_sec")
            ended = record.get("finished_monotonic_sec")
            if started is not None and (ended is None or ended < started):
                issue("invalid_task_timing", f"task record {index} timing is invalid")
            budgets = record.get("budgets")
            attempts = _count(record.get("attempt_count"))
            max_attempts = (
                _count(budgets.get("max_attempts")) if isinstance(budgets, Mapping) else None
            )
            if attempts is not None and max_attempts is not None and attempts > max_attempts:
                issue(
                    "attempt_budget_exceeded",
                    f"task record {index} made more attempts than its budget",
                )
            item = identity(record, f"task record {index}")
            if item is not None:
                sequence, request_id, task_id = item
                if request_id in request_ids or sequence in by_sequence:
                    issue("request_identity_drift", "task records contain duplicate identities")
                request_ids.add(request_id)
                by_sequence[sequence] = (request_id, task_id)
    if isinstance(merges, list):
        for index, row in enumerate(merges):
            if not isinstance(row, Mapping):
                continue
            item = identity(row, f"merge record {index}")
            if item is not None:
                sequence, request_id, task_id = item
                if sequence in by_sequence and by_sequence[sequence] != (request_id, task_id):
                    issue(
                        "request_identity_drift",
                        "a merge record names a different request or task than its task record",
                    )

    verification = report.get("overlap_verification")
    if verification is not None:
        if not isinstance(verification, Mapping):
            issue("invalid_overlap_verification", "overlap verification is invalid")
        else:
            if verification.get("within_worker_cap") is not True:
                issue("worker_bound_exceeded", "overlap verification reports a cap breach")
            if verification.get("merged_in_submission_order") is not True:
                issue(
                    "nondeterministic_merge_order",
                    "overlap verification reports an out-of-order merge",
                )
            if (
                isinstance(overlap, Mapping)
                and verification.get("interval_max_concurrency")
                != overlap.get("max_concurrency")
            ):
                issue(
                    "overlap_verification_drift",
                    "overlap verification drifted from the interval summary",
                )

    attempts_block = report.get("attempts")
    if attempts_block is not None and (
        not isinstance(attempts_block, Mapping)
        or attempts_block.get("llm_attributes_mutated") is not False
    ):
        issue("llm_mutation_overclaim", "per-request budgets must not mutate LLM objects")

    sink = report.get("execution_record_sink")
    if isinstance(sink, Mapping) and sink.get("configured") is True:
        if sink.get("error") is not None or (
            finished is not None and sink.get("delivered_count") != finished
        ):
            issue(
                "execution_records_not_saved",
                "the execution record sink did not receive every finished record",
            )
    return {"schema": ASYNC_LLM_SAMPLER_CONTROLLER_SCHEMA, "ok": not issues, "issues": issues}
