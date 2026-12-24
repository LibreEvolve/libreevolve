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
  monotonic clock and counts overlapping calls exactly.

Boundaries, stated plainly: this is one local process. It is not a
distributed sampler and it does not resume pending work after a restart.
Cancelling a running provider call stops waiting for it only after its thread
returns; provider-side charges for calls already dispatched are not undone.
The serial loop in ``core/loop.py`` does not use this controller yet.
"""

from __future__ import annotations

import asyncio
from collections import deque
from collections.abc import Callable, Iterable, Mapping, Sequence
from copy import deepcopy
from dataclasses import dataclass, field, replace
import time
from typing import Any

from libreevolve.core.async_evaluator import (
    INTERVAL_OVERLAP_SCHEMA,
    MAX_TELEMETRY_RECORDS,
    interval_overlap_summary,
)


ASYNC_LLM_SAMPLER_CONTROLLER_SCHEMA = "libreevolve.async_llm_sampler_controller.v1"
ASYNC_LLM_SAMPLER_EXECUTION_SCHEMA = "libreevolve.async_llm_sampler_execution.v1"
MAX_ASYNC_LLM_SAMPLER_WORKERS = 64
MAX_ASYNC_LLM_QUEUE_CAPACITY = 4096

STATUS_SUCCEEDED = "succeeded"
STATUS_FAILED = "failed"
STATUS_CANCELLED = "cancelled"
SAMPLER_STATUSES = (STATUS_CANCELLED, STATUS_FAILED, STATUS_SUCCEEDED)

__all__ = [
    "ASYNC_LLM_SAMPLER_CONTROLLER_SCHEMA",
    "ASYNC_LLM_SAMPLER_EXECUTION_SCHEMA",
    "MAX_ASYNC_LLM_QUEUE_CAPACITY",
    "MAX_ASYNC_LLM_SAMPLER_WORKERS",
    "AsyncLLMSamplerController",
    "SamplerClosed",
    "SamplerOutcome",
    "SamplerRequest",
    "SamplerTicket",
    "validate_async_sampler_report",
]


class SamplerClosed(RuntimeError):
    """Raised when work is submitted to a closed sampler controller."""


@dataclass(frozen=True)
class SamplerRequest:
    """One proposal request; ``request_id`` must be unique per controller."""

    request_id: str
    prompt: str
    role: str = "mutation"
    context: Mapping[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        for name in ("request_id", "prompt", "role"):
            value = getattr(self, name)
            if not isinstance(value, str) or not value:
                raise ValueError(f"SamplerRequest.{name} must be non-empty text")
        if not isinstance(self.context, Mapping):
            raise ValueError("SamplerRequest.context must be a mapping")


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
    return value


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
        normalized[scope] = limit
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
        self._clock = clock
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
                for job in self._jobs.values():
                    if job.state == "queued":
                        self._finish_cancelled(job)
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
            sequence = self._next_sequence
            self._next_sequence += 1
            worker_index = sequence % self._worker_count
            ticket = SamplerTicket(
                sequence=sequence,
                request_id=request.request_id,
                task_id=f"llm_sampler_call:{sequence:08d}",
                worker_id=self._worker_records[worker_index]["worker_id"],
            )
            job = _Job(ticket=ticket, request=request, worker_index=worker_index)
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
            async with condition:
                item.state = "running"
                self._queued -= 1
                self._overlap_pairs += self._running
                self._running += 1
                self._max_running = max(self._max_running, self._running)
                started = self._clock()
                condition.notify_all()
            call_start = _llm_call_count(llm)
            response: str | None = None
            backend_idx: int | None = None
            error: BaseException | None = None
            try:
                value = await asyncio.to_thread(
                    llm.generate, item.request.prompt, role=item.request.role
                )
                if (
                    not isinstance(value, tuple)
                    or len(value) != 2
                    or not isinstance(value[0], str)
                    or isinstance(value[1], bool)
                    or not isinstance(value[1], int)
                ):
                    raise TypeError("LLM generate must return (text, backend_index)")
                response, backend_idx = value
            except asyncio.CancelledError:
                raise
            except BaseException as exc:  # recorded; non-Exception re-raised by collect
                error = exc
            finished = self._clock()
            call_records = _llm_call_span(llm, call_start)
            async with condition:
                self._running -= 1
                self._finish(item, started, finished, response, backend_idx, call_records, error)
                record["completed_count"] += 1
                if error is not None:
                    record["failed_count"] += 1
                condition.notify_all()
        record["lifecycle_status"] = "stopped"

    def _finish(
        self,
        job: _Job,
        started: float,
        finished: float,
        response: str | None,
        backend_idx: int | None,
        call_records: list[dict[str, Any]],
        error: BaseException | None,
    ) -> None:
        status = STATUS_SUCCEEDED if error is None else STATUS_FAILED
        mutation_call = dict(call_records[-1]) if call_records else None
        execution = {
            "schema": ASYNC_LLM_SAMPLER_EXECUTION_SCHEMA,
            "task_id": job.ticket.task_id,
            "request_id": job.request.request_id,
            "submission_order": job.ticket.sequence,
            "completion_order": len(self._completion_order),
            "worker_id": job.ticket.worker_id,
            "status": status,
            "started_monotonic_sec": started,
            "finished_monotonic_sec": finished,
            "call_record_count": len(call_records),
            "error_type": None if error is None else type(error).__name__,
        }
        self._completion_order.append(job.ticket.sequence)
        self._task_records.append(dict(execution))
        job.state = status
        job.outcome = SamplerOutcome(
            sequence=job.ticket.sequence,
            request=job.request,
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
        self._status_counts[status] += 1
        if status == STATUS_SUCCEEDED:
            self._tasks[job.ticket.task_id] = {
                "worker_index": job.worker_index,
                "backend_idx": backend_idx,
                "call_id": (
                    mutation_call.get("id") if isinstance(mutation_call, Mapping) else None
                ),
                "merged": False,
                "rewarded": False,
            }

    def _finish_cancelled(self, job: _Job) -> None:
        self._queued -= 1
        job.state = STATUS_CANCELLED
        execution = {
            "schema": ASYNC_LLM_SAMPLER_EXECUTION_SCHEMA,
            "task_id": job.ticket.task_id,
            "request_id": job.request.request_id,
            "submission_order": job.ticket.sequence,
            "completion_order": None,
            "worker_id": job.ticket.worker_id,
            "status": STATUS_CANCELLED,
            "started_monotonic_sec": None,
            "finished_monotonic_sec": None,
            "call_record_count": 0,
            "error_type": None,
        }
        self._task_records.append(dict(execution))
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

    # -------------------------------------------------------------------- merge

    async def collect(self, *, wait: bool = False) -> list[SamplerOutcome]:
        """Release finished outcomes in submission order.

        Only the contiguous prefix of finished requests is released; a slow
        early request holds back later ones. With ``wait`` the call waits until
        at least one outcome is released or nothing is outstanding. A
        ``BaseException`` that is not an ``Exception`` raised by ``generate``
        is re-raised unchanged when its outcome is reached.
        """

        if not self._started:
            return []
        condition = self._condition
        assert condition is not None
        released: list[SamplerOutcome] = []
        async with condition:
            while True:
                job = self._jobs.get(self._next_merge)
                if job is not None and job.outcome is not None:
                    error = job.outcome.error
                    if error is not None and not isinstance(error, Exception):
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
                "status": outcome.status,
            }
        )
        return outcome

    async def sample_all(self, requests: Iterable[SamplerRequest]) -> list[SamplerOutcome]:
        """Submit ``requests`` with backpressure; return outcomes in submission order.

        If a submission fails, its exception propagates; outcomes not yet
        merged stay collectable with :meth:`collect`.
        """

        request_list = list(requests)
        await self.start()
        outcomes: list[SamplerOutcome] = []

        async def produce() -> None:
            for request in request_list:
                await self.submit(request)

        producer = asyncio.create_task(produce())
        try:
            while len(outcomes) < len(request_list):
                if producer.done() and producer.exception() is not None:
                    break
                batch = await self.collect(wait=True)
                if not batch:
                    # Nothing outstanding yet: let the producer submit.
                    await asyncio.sleep(0)
                outcomes.extend(batch)
            await producer
        except BaseException:
            producer.cancel()
            raise
        return outcomes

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
        recorder = getattr(llm, "record_reward", None)
        try:
            if callable(recorder):
                event = await asyncio.to_thread(
                    recorder, item.task["backend_idx"], item.reward, item.task["call_id"]
                )
                event = dict(event) if isinstance(event, Mapping) else None
            else:
                event = None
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
            (dict(record) for record in self._task_records),
            key=lambda record: record["submission_order"],
        )
        intervals = [
            (record["started_monotonic_sec"], record["finished_monotonic_sec"])
            for record in records
            if record["started_monotonic_sec"] is not None
        ]
        finished = sum(self._status_counts.values())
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
                "reserved_calls_by_role": dict(sorted(self._role_calls.items())),
            },
            "task_record_limit": self._telemetry_limit,
            "task_records": records,
            "task_records_truncated": finished > len(records),
            "merge_records": list(self._merge_records),
            "merge_records_truncated": self._merge_count > len(self._merge_records),
            "interval_overlap": interval_overlap_summary(intervals),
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

    merges = report.get("merge_records")
    if not isinstance(merges, list):
        issue("invalid_merges", "merge records are invalid")
    else:
        pairs = [
            (row.get("merge_order"), row.get("submission_order"))
            for row in merges
            if isinstance(row, Mapping)
        ]
        if len(pairs) != len(merges) or any(
            not isinstance(order, int) or order != submission for order, submission in pairs
        ):
            issue(
                "nondeterministic_merge_order",
                "merges must follow increasing, gap-free submission order",
            )
    records = report.get("task_records")
    if not isinstance(records, list):
        issue("invalid_task_records", "task records are invalid")
    else:
        for index, record in enumerate(records):
            if not isinstance(record, Mapping):
                issue("invalid_task_record", f"task record {index} is invalid")
                continue
            started = record.get("started_monotonic_sec")
            ended = record.get("finished_monotonic_sec")
            if started is not None and (ended is None or ended < started):
                issue("invalid_task_timing", f"task record {index} timing is invalid")
    return {"schema": ASYNC_LLM_SAMPLER_CONTROLLER_SCHEMA, "ok": not issues, "issues": issues}
