"""Asyncio facade for bounded local candidate evaluation.

``AsyncCandidateEvaluationController`` lets an asyncio caller evaluate
candidates concurrently without blocking its event loop. It does not run a
second scheduler: every job goes through one
:class:`~libreevolve.core.async_coordinator.BoundedEvaluationCoordinator`
(issue #182), which owns the worker threads, the bounded queue, receipt
validation and in-order archive admission. This module adds:

* asyncio backpressure: :meth:`AsyncCandidateEvaluationController.submit`
  awaits, instead of raising, while the coordinator queue or the uncollected
  backlog is full;
* deterministic outcome validation: released evaluations must arrive in
  increasing, gap-free submission order and match the job submitted under that
  sequence, otherwise :class:`AsyncOutcomeOrderError` is raised;
* interval telemetry: start and finish times (from an injectable monotonic
  clock) for each evaluation, exact counts of overlapping evaluations, and a
  report validator, :func:`validate_async_evaluation_report`.

Boundaries, stated plainly: workers are local threads in one process. This is
not a distributed evaluator and not a security sandbox. A timed-out or
cancelled running evaluation keeps its thread until ``evaluate`` returns.
"""

from __future__ import annotations

import asyncio
from collections import deque
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field, replace
import math
import threading
import time
from typing import Any

from libreevolve.core.async_coordinator import (
    ASYNC_COORDINATOR_SCHEMA,
    MAX_ASYNC_EVALUATION_QUEUE_CAPACITY,
    MAX_ASYNC_EVALUATION_WORKERS,
    STATUS_CANCELLED,
    STATUS_EVALUATED,
    STATUS_FAILED,
    STATUS_TIMED_OUT,
    BoundedEvaluationCoordinator,
    CompletedEvaluation,
    EvaluateFn,
    EvaluationJob,
    EvaluationTicket,
    QueueFull,
)
from libreevolve.core.candidate import CandidateWorkspace
from libreevolve.core.evaluator import EvaluationResult


ASYNC_EVALUATION_CONTROLLER_SCHEMA = (
    "libreevolve.async_candidate_evaluation_controller.v1"
)
ASYNC_EVALUATION_EXECUTION_SCHEMA = "libreevolve.async_candidate_evaluation_execution.v1"
INTERVAL_OVERLAP_SCHEMA = "libreevolve.async_interval_overlap.v1"
MAX_TELEMETRY_RECORDS = 10_000

# ``submit`` backpressure modes. ``wait`` (the default) awaits both a full queue
# and a full uncollected backlog. ``wait_for_queue`` awaits queue capacity but
# raises :class:`QueueFull` at once on a full backlog, which a caller that is
# itself the only collector must do to avoid deadlock (the coordinator's own
# blocking ``submit`` contract). ``refuse`` raises on either.
BACKPRESSURE_WAIT = "wait"
BACKPRESSURE_WAIT_FOR_QUEUE = "wait_for_queue"
BACKPRESSURE_REFUSE = "refuse"
BACKPRESSURE_MODES = (BACKPRESSURE_WAIT, BACKPRESSURE_WAIT_FOR_QUEUE, BACKPRESSURE_REFUSE)

__all__ = [
    "ASYNC_EVALUATION_CONTROLLER_SCHEMA",
    "BACKPRESSURE_MODES",
    "BACKPRESSURE_REFUSE",
    "BACKPRESSURE_WAIT",
    "BACKPRESSURE_WAIT_FOR_QUEUE",
    "ASYNC_EVALUATION_EXECUTION_SCHEMA",
    "INTERVAL_OVERLAP_SCHEMA",
    "AsyncCandidateEvaluationController",
    "AsyncEvaluationOutcome",
    "AsyncOutcomeOrderError",
    "interval_overlap_summary",
    "validate_async_evaluation_report",
]


class AsyncOutcomeOrderError(RuntimeError):
    """Raised when a released outcome breaks submission order or identity."""


@dataclass(frozen=True)
class AsyncEvaluationOutcome:
    """One evaluation released in submission order.

    ``job`` is the job the caller submitted; ``completed`` is the coordinator's
    record (status, result, worker and admission); ``execution`` is telemetry.
    """

    job: EvaluationJob
    completed: CompletedEvaluation
    execution: dict[str, Any] = field(default_factory=dict)

    @property
    def sequence(self) -> int:
        return self.completed.sequence

    @property
    def candidate_id(self) -> str:
        return self.completed.candidate_id

    @property
    def status(self) -> str:
        return self.completed.status

    @property
    def result(self) -> EvaluationResult | None:
        return self.completed.result

    @property
    def admission(self) -> dict | None:
        return self.completed.admission


# --------------------------------------------------------------------- intervals


def interval_overlap_summary(intervals: Iterable[tuple[float, float]]) -> dict[str, Any]:
    """Summarize how much a set of ``(start, finish)`` intervals overlap.

    Intervals that only touch (one finishes exactly when another starts) do not
    overlap, and zero-length intervals overlap nothing. ``compression_ratio`` is the summed interval length divided by the
    length of their union: 1.0 means fully serial work, larger means overlap.
    """

    normalized: list[tuple[float, float]] = []
    for index, interval in enumerate(intervals):
        if not isinstance(interval, tuple) or len(interval) != 2:
            raise ValueError(f"interval {index} must be a (start, finish) tuple")
        start, finish = interval
        for value in (start, finish):
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                raise ValueError(f"interval {index} bounds must be numbers")
            if not math.isfinite(value):
                raise ValueError(f"interval {index} bounds must be finite")
        if finish < start:
            raise ValueError(f"interval {index} finishes before it starts")
        normalized.append((float(start), float(finish)))

    # Finishes sort before starts at the same instant, so touching intervals
    # never count as concurrent. Zero-length intervals take no time and are
    # left out of the sweep.
    spans = [(start, finish) for start, finish in normalized if finish > start]
    events = sorted(
        [(start, 1) for start, _ in spans] + [(finish, 0) for _, finish in spans]
    )
    active = 0
    max_concurrency = 0
    overlapping_pairs = 0
    union = 0.0
    union_start: float | None = None
    for instant, is_start in events:
        if is_start:
            if active == 0:
                union_start = instant
            overlapping_pairs += active
            active += 1
            max_concurrency = max(max_concurrency, active)
        else:
            active -= 1
            if active == 0 and union_start is not None:
                union += instant - union_start
                union_start = None
    total = sum(finish - start for start, finish in normalized)
    return {
        "schema": INTERVAL_OVERLAP_SCHEMA,
        "interval_count": len(normalized),
        "max_concurrency": max_concurrency,
        "overlapping_pair_count": overlapping_pairs,
        "interval_sum": total,
        "union_length": union,
        "compression_ratio": (total / union) if union > 0 else None,
    }


# -------------------------------------------------------------------- controller


def _positive_int(name: str, value: object, *, maximum: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or not 1 <= value <= maximum:
        raise ValueError(f"{name} must be an integer between 1 and {maximum}")
    return value


class AsyncCandidateEvaluationController:
    """Evaluate candidates concurrently from asyncio, released in submission order.

    ``worker_count`` and ``queue_capacity`` bound the underlying coordinator;
    ``max_backlog`` (default ``queue_capacity + worker_count``) bounds how many
    submitted evaluations may wait to be collected. ``admit`` is forwarded to
    the coordinator and therefore runs serially, in submission order.
    """

    def __init__(
        self,
        evaluate: EvaluateFn,
        *,
        worker_count: int,
        queue_capacity: int,
        admit: Callable[[CompletedEvaluation], dict] | None = None,
        timeout_sec: float | None = None,
        max_backlog: int | None = None,
        clock: Callable[[], float] = time.monotonic,
        telemetry_limit: int = 200,
    ) -> None:
        if not callable(evaluate):
            raise ValueError("evaluate must be callable")
        if not callable(clock):
            raise ValueError("clock must be callable")
        self._worker_count = _positive_int(
            "worker_count", worker_count, maximum=MAX_ASYNC_EVALUATION_WORKERS
        )
        self._queue_capacity = _positive_int(
            "queue_capacity", queue_capacity, maximum=MAX_ASYNC_EVALUATION_QUEUE_CAPACITY
        )
        self._telemetry_limit = _positive_int(
            "telemetry_limit", telemetry_limit, maximum=MAX_TELEMETRY_RECORDS
        )
        self._evaluate = evaluate
        self._clock = clock
        self._coordinator = BoundedEvaluationCoordinator(
            self._timed_evaluate,
            worker_count=self._worker_count,
            queue_capacity=self._queue_capacity,
            admit=admit,
            timeout_sec=timeout_sec,
            clock=clock,
            max_backlog=max_backlog,
        )
        self._max_backlog: int = self._coordinator.snapshot()["max_backlog"]

        # Shared with coordinator worker threads.
        self._lock = threading.Lock()
        self._candidate_by_workspace: dict[int, str] = {}
        self._intervals: dict[str, tuple[float, float | None]] = {}
        self._running = 0
        self._max_running = 0
        self._overlap_pairs = 0

        # Event-loop state.
        self._condition: asyncio.Condition | None = None
        self._loop: asyncio.AbstractEventLoop | None = None
        self._jobs: dict[int, EvaluationJob] = {}
        self._job_by_candidate: dict[str, EvaluationJob] = {}
        self._workspaces: dict[str, CandidateWorkspace] = {}
        self._reserved = 0
        self._batch_owner: object | None = None
        self._collecting = False
        self._carry: list[AsyncEvaluationOutcome] = []
        self._submitted = 0
        self._released = 0
        self._next_release = 0
        self._backpressure_waits = 0
        self._status_counts = {
            status: 0
            for status in sorted(
                (STATUS_CANCELLED, STATUS_EVALUATED, STATUS_FAILED, STATUS_TIMED_OUT)
            )
        }
        self._records: deque[dict[str, Any]] = deque(maxlen=self._telemetry_limit)
        self._closed = False
        self._close_error: str | None = None
        self._final_coordinator: dict[str, Any] | None = None

    # ---------------------------------------------------------------- lifecycle

    async def __aenter__(self) -> "AsyncCandidateEvaluationController":
        self._ensure_condition()
        self._coordinator.start()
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

    async def aclose(
        self, *, cancel_pending: bool = False, join_timeout: float | None = 10.0
    ) -> dict[str, Any]:
        """Stop accepting work, drain workers and return the final report.

        Without ``cancel_pending`` queued work is still evaluated. Results that
        were not collected stay collectable with :meth:`collect`.
        ``join_timeout`` is forwarded to the coordinator's ``close``.
        """

        if not self._closed:
            self._closed = True
            self._wake_submitters()
            self._final_coordinator = await asyncio.to_thread(
                self._coordinator.close,
                cancel_pending=cancel_pending,
                join_timeout=join_timeout,
            )
            condition = self._ensure_condition()
            async with condition:
                condition.notify_all()
        return self.snapshot()

    def _ensure_condition(self) -> asyncio.Condition:
        if self._condition is None:
            self._condition = asyncio.Condition()
        return self._condition

    # --------------------------------------------------------------- submission

    async def submit(
        self, job: EvaluationJob, *, backpressure: str = BACKPRESSURE_WAIT
    ) -> EvaluationTicket:
        """Queue ``job``, awaiting while the queue or uncollected backlog is full.

        ``backpressure`` selects what a full queue or backlog does (see
        ``BACKPRESSURE_MODES``); a refused submission raises
        :class:`~libreevolve.core.async_coordinator.QueueFull` and leaves no
        trace in the controller.
        """

        return await self._submit(job, backpressure=backpressure, owner=None)

    async def _submit(
        self, job: EvaluationJob, *, backpressure: str, owner: object | None
    ) -> EvaluationTicket:
        if not isinstance(job, EvaluationJob):
            raise ValueError("job must be an EvaluationJob")
        if backpressure not in BACKPRESSURE_MODES:
            raise ValueError(f"backpressure must be one of {BACKPRESSURE_MODES}")
        condition = self._ensure_condition()
        self._loop = asyncio.get_running_loop()
        waited = False
        async with condition:
            while True:
                if self._closed:
                    raise RuntimeError("async evaluation controller is closed")
                if self._batch_owner is not None and self._batch_owner is not owner:
                    raise RuntimeError("evaluation batch owns the controller")
                if job.candidate_id in self._job_by_candidate:
                    raise ValueError(
                        f"duplicate candidate_id {job.candidate_id!r} in evaluation controller"
                    )
                if self._pending_admissions() + self._reserved < self._max_backlog:
                    break
                if backpressure != BACKPRESSURE_WAIT:
                    raise QueueFull("admission backlog is full; collect results first")
                waited = True
                await condition.wait()
            self._reserved += 1
            self._job_by_candidate[job.candidate_id] = job
            # There must be no suspension between acceptance and registration.
            # Waiting for capacity never submits work from a background thread.
            workspace = replace(job.workspace)
            internal = replace(job, workspace=workspace)
            with self._lock:
                self._candidate_by_workspace[id(workspace)] = job.candidate_id
            self._workspaces[job.candidate_id] = workspace
            try:
                while True:
                    if self._closed:
                        raise RuntimeError("async evaluation controller is closed")
                    try:
                        ticket = self._coordinator.submit(internal, block=False)
                        break
                    except QueueFull:
                        if backpressure == BACKPRESSURE_REFUSE:
                            raise
                        waited = True
                        await condition.wait()
            except BaseException:
                with self._lock:
                    self._candidate_by_workspace.pop(id(workspace), None)
                self._workspaces.pop(job.candidate_id, None)
                self._reserved -= 1
                self._job_by_candidate.pop(job.candidate_id, None)
                condition.notify_all()
                raise
            self._reserved -= 1
            self._submitted += 1
            if waited:
                self._backpressure_waits += 1
            self._jobs[ticket.sequence] = job
            condition.notify_all()
            return ticket

    def _wake_submitters(self) -> None:
        """Notify the event loop after a worker or cancellation frees queue space."""
        loop = self._loop
        if loop is None or loop.is_closed():
            return

        async def notify() -> None:
            condition = self._ensure_condition()
            async with condition:
                condition.notify_all()

        def schedule() -> None:
            loop.create_task(notify())

        try:
            loop.call_soon_threadsafe(schedule)
        except RuntimeError:
            # The loop may have closed between the check and the call.
            pass

    def cancel(self, sequence: int) -> bool:
        """Cancel a queued or running evaluation; see the coordinator's ``cancel``."""

        cancelled = self._coordinator.cancel(sequence)
        if cancelled:
            self._wake_submitters()
        return cancelled

    # --------------------------------------------------------------- collection

    async def collect(
        self, *, wait: bool = False, timeout: float | None = None
    ) -> list[AsyncEvaluationOutcome]:
        """Release finished evaluations in submission order.

        Admission (the ``admit`` callback) happens in a worker thread under the
        coordinator's admission lock. With ``wait`` the call waits until at
        least one evaluation is released or nothing is outstanding.
        """

        return await self._collect(wait=wait, timeout=timeout, owner=None)

    async def _collect(
        self, *, wait: bool, timeout: float | None, owner: object | None
    ) -> list[AsyncEvaluationOutcome]:
        condition = self._ensure_condition()
        async with condition:
            if self._batch_owner is not None and self._batch_owner is not owner:
                raise RuntimeError("evaluation batch owns the controller")
            if self._collecting:
                raise RuntimeError("evaluation collection is already in progress")
            if self._carry:
                outcomes, self._carry = self._carry, []
                return outcomes
            self._collecting = True

        async def collect_once() -> list[AsyncEvaluationOutcome]:
            released = await asyncio.to_thread(
                self._coordinator.collect, wait=wait, timeout=timeout
            )
            return [self._validated_outcome(completed) for completed in released]

        task = asyncio.create_task(collect_once())
        try:
            result = await asyncio.shield(task)
        except asyncio.CancelledError:
            # A thread cannot be cancelled. Keep its eventual results available
            # and retain collection ownership until they have been saved.
            def preserve(done: asyncio.Task[list[AsyncEvaluationOutcome]]) -> None:
                if not done.cancelled() and done.exception() is None:
                    self._carry.extend(done.result())
                self._collecting = False
                self._wake_submitters()

            task.add_done_callback(preserve)
            raise
        except BaseException:
            self._collecting = False
            self._wake_submitters()
            raise
        self._collecting = False
        self._wake_submitters()
        return result

    async def evaluate_all(
        self, jobs: Iterable[EvaluationJob]
    ) -> list[AsyncEvaluationOutcome]:
        """Exclusively submit and collect a batch in submission order.

        Existing submissions, reservations, collections, and other batches are
        refused before any batch work is submitted or admitted. On failure or
        cancellation, already released results remain available to collect.
        """
        job_list = list(jobs)
        condition = self._ensure_condition()
        owner = object()
        async with condition:
            if (
                self._batch_owner is not None
                or self._reserved
                or self._collecting
                or self._submitted != self._next_release
                or self._carry
            ):
                raise RuntimeError("evaluation batch requires an idle controller")
            if self._closed:
                raise RuntimeError("async evaluation controller is closed")
            self._batch_owner = owner
            first = self._next_release

        outcomes: list[AsyncEvaluationOutcome] = []

        async def produce() -> None:
            try:
                for job in job_list:
                    await self._submit(job, backpressure=BACKPRESSURE_WAIT, owner=owner)
            finally:
                async with condition:
                    condition.notify_all()

        producer = asyncio.create_task(produce())
        try:
            while len(outcomes) < len(job_list):
                async with condition:
                    while self._next_release >= self._submitted and not producer.done():
                        await condition.wait()
                if producer.done() and producer.exception() is not None:
                    break
                if self._next_release >= self._submitted:
                    break
                # A finite wait lets cancellation settle the collection thread
                # without leaving it to consume a later caller's admission.
                collector = asyncio.create_task(
                    self._collect(wait=True, timeout=0.05, owner=owner)
                )
                try:
                    outcomes.extend(await asyncio.shield(collector))
                except asyncio.CancelledError:
                    outcomes.extend(await collector)
                    raise
            await producer
            if len(outcomes) != len(job_list) or (
                outcomes and outcomes[0].sequence != first
            ):
                raise AsyncOutcomeOrderError("evaluate_all did not release every submitted job")
            return outcomes
        except BaseException:
            producer.cancel()
            try:
                await producer
            except BaseException:
                pass
            self._carry.extend(outcomes)
            raise
        finally:
            async with condition:
                self._batch_owner = None
                condition.notify_all()

    def _pending_admissions(self) -> int:
        return int(self._coordinator.snapshot()["pending_admission_count"])

    def _validated_outcome(self, completed: CompletedEvaluation) -> AsyncEvaluationOutcome:
        expected = self._next_release
        if completed.sequence != expected:
            raise AsyncOutcomeOrderError(
                f"released sequence {completed.sequence} but expected {expected}"
            )
        job = self._jobs.pop(completed.sequence, None)
        if job is None or job.candidate_id != completed.candidate_id:
            raise AsyncOutcomeOrderError(
                f"released sequence {completed.sequence} does not match its submitted job"
            )
        self._next_release += 1
        self._released += 1
        self._status_counts[completed.status] += 1
        self._job_by_candidate.pop(job.candidate_id, None)
        workspace = self._workspaces.pop(job.candidate_id, None)
        with self._lock:
            if workspace is not None and completed.status in (
                STATUS_EVALUATED,
                STATUS_FAILED,
            ):
                # A timed-out or cancelled thread may still be running; the
                # coordinator keeps its job (and workspace) alive, so the
                # mapping stays valid until that thread finishes.
                self._candidate_by_workspace.pop(id(workspace), None)
            started, finished = self._intervals.pop(job.candidate_id, (None, None))
        execution = {
            "schema": ASYNC_EVALUATION_EXECUTION_SCHEMA,
            "task_id": f"candidate_evaluation:{completed.sequence:08d}",
            "candidate_id": completed.candidate_id,
            "submission_order": completed.sequence,
            "admission_order": completed.admission_order,
            "worker_id": completed.worker_id,
            "status": completed.status,
            "error_type": completed.error_type,
            "started_monotonic_sec": started,
            "finished_monotonic_sec": finished,
            "evaluation_sec": (
                None if started is None or finished is None else finished - started
            ),
        }
        self._records.append(dict(execution))
        return AsyncEvaluationOutcome(job=job, completed=completed, execution=execution)

    # ------------------------------------------------------------ worker thread

    def _timed_evaluate(
        self, workspace: CandidateWorkspace, diff_error: object | None
    ) -> EvaluationResult:
        # The coordinator removed this job from its queue before calling us.
        self._wake_submitters()
        with self._lock:
            candidate_id = self._candidate_by_workspace.get(id(workspace))
            self._overlap_pairs += self._running
            self._running += 1
            self._max_running = max(self._max_running, self._running)
            started = self._clock()
            if candidate_id is not None:
                self._intervals[candidate_id] = (started, None)
        try:
            return self._evaluate(workspace, diff_error)
        finally:
            with self._lock:
                finished = self._clock()
                self._running -= 1
                if candidate_id is not None and candidate_id in self._intervals:
                    self._intervals[candidate_id] = (started, finished)

    # ---------------------------------------------------------------- telemetry

    def snapshot(self) -> dict[str, Any]:
        coordinator = self._final_coordinator or self._coordinator.snapshot()
        records = sorted(
            (dict(record) for record in self._records),
            key=lambda record: record["submission_order"],
        )
        intervals = [
            (record["started_monotonic_sec"], record["finished_monotonic_sec"])
            for record in records
            if record["started_monotonic_sec"] is not None
            and record["finished_monotonic_sec"] is not None
        ]
        with self._lock:
            running = self._running
            max_running = self._max_running
            overlap_pairs = self._overlap_pairs
        report: dict[str, Any] = {
            "schema": ASYNC_EVALUATION_CONTROLLER_SCHEMA,
            "status": (
                "terminal_async_evaluation_controller_drained"
                if self._closed and coordinator["closed"]
                else "async_evaluation_controller_running"
            ),
            "controller_model": "asyncio_facade_over_bounded_local_thread_coordinator",
            "distributed": False,
            "security_sandbox": False,
            "worker_count": self._worker_count,
            "queue_capacity": self._queue_capacity,
            "max_backlog": self._max_backlog,
            "submitted_count": self._submitted,
            "released_count": self._released,
            "uncollected_count": self._submitted - self._released,
            "status_counts": dict(self._status_counts),
            "backpressure_wait_count": self._backpressure_waits,
            "running_evaluations": running,
            "max_running_observed": max_running,
            "overlapping_pair_count": overlap_pairs,
            "deterministic_admission_policy": "increasing_submission_order",
            "task_record_limit": self._telemetry_limit,
            "task_records": records,
            "task_records_truncated": self._released > len(records),
            "interval_overlap": interval_overlap_summary(intervals),
            "close_error": self._close_error,
            "coordinator": coordinator,
        }
        report["validation"] = validate_async_evaluation_report(report)
        return report


# --------------------------------------------------------------------- validator


def _count(value: object) -> int | None:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        return None
    return value


def validate_async_evaluation_report(report: object) -> dict[str, Any]:
    """Check a terminal controller report for drift, overclaims and order breaks."""

    issues: list[dict[str, str]] = []

    def issue(code: str, message: str) -> None:
        issues.append({"code": code, "message": message})

    if not isinstance(report, Mapping):
        issue("invalid_report", "report must be a mapping")
        return {"schema": ASYNC_EVALUATION_CONTROLLER_SCHEMA, "ok": False, "issues": issues}
    if report.get("schema") != ASYNC_EVALUATION_CONTROLLER_SCHEMA:
        issue("invalid_schema", "unsupported schema")
    if report.get("status") != "terminal_async_evaluation_controller_drained":
        issue("not_terminal", "validated reports must be closed and drained")
    if report.get("distributed") is not False:
        issue("distributed_overclaim", "evaluation runs in one local process")
    if report.get("security_sandbox") is not False:
        issue("sandbox_overclaim", "local threads are not a security sandbox")

    workers = _count(report.get("worker_count"))
    capacity = _count(report.get("queue_capacity"))
    if not workers or not capacity:
        issue("invalid_bounds", "worker_count and queue_capacity must be positive")

    submitted = _count(report.get("submitted_count"))
    released = _count(report.get("released_count"))
    uncollected = _count(report.get("uncollected_count"))
    counts = report.get("status_counts")
    if (
        submitted is None
        or released is None
        or uncollected is None
        or not isinstance(counts, Mapping)
        or any(_count(value) is None for value in counts.values())
    ):
        issue("invalid_counts", "controller counts are invalid")
    else:
        if released > submitted:
            issue("count_mismatch", "more evaluations released than submitted")
        if released + uncollected != submitted:
            issue("count_mismatch", "released and uncollected counts do not reconcile")
        if sum(counts.values()) != released:
            issue("count_mismatch", "status counts do not reconcile with releases")
    if _count(report.get("running_evaluations")) != 0:
        issue("work_still_running", "terminal reports have no running evaluations")

    max_running = _count(report.get("max_running_observed"))
    if max_running is None or (workers and max_running > workers):
        issue("worker_bound_exceeded", "more evaluations ran than workers exist")
    overlap = report.get("interval_overlap")
    if not isinstance(overlap, Mapping) or overlap.get("schema") != INTERVAL_OVERLAP_SCHEMA:
        issue("invalid_interval_overlap", "interval overlap summary is missing")
    elif workers and (_count(overlap.get("max_concurrency")) or 0) > workers:
        issue("worker_bound_exceeded", "intervals overlap beyond the worker count")

    records = report.get("task_records")
    limit = _count(report.get("task_record_limit"))
    truncated = report.get("task_records_truncated")
    intervals: list[tuple[float, float]] = []
    valid_intervals = True
    sample_counts = {status: 0 for status in (
        STATUS_EVALUATED, STATUS_FAILED, STATUS_CANCELLED, STATUS_TIMED_OUT
    )}

    def finite_number(value: object) -> bool:
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            return False
        try:
            return math.isfinite(value)
        except OverflowError:
            return False

    if not limit or limit > MAX_TELEMETRY_RECORDS or not isinstance(truncated, bool):
        issue("invalid_task_records", "task record limit or truncation flag is invalid")
    if not isinstance(records, list):
        issue("invalid_task_records", "task records are invalid")
        valid_intervals = False
    else:
        if released is not None and limit:
            expected_length = min(released, limit)
            if len(records) != expected_length or truncated is not (released > len(records)):
                issue("invalid_task_records", "task records do not match the retained suffix")
        orders: list[int] = []
        for index, record in enumerate(records):
            if not isinstance(record, Mapping):
                issue("invalid_task_record", f"task record {index} is invalid")
                valid_intervals = False
                continue
            order = _count(record.get("submission_order"))
            admission_order = _count(record.get("admission_order"))
            if order is None or admission_order is None or order != admission_order:
                issue(
                    "nondeterministic_admission_order",
                    f"task record {index} has invalid or inconsistent orders",
                )
            if order is not None:
                orders.append(order)
            started = record.get("started_monotonic_sec")
            finished = record.get("finished_monotonic_sec")
            duration = record.get("evaluation_sec")
            status = record.get("status")
            if not isinstance(status, str) or status not in sample_counts:
                issue("invalid_task_record", f"task record {index} has invalid status")
            else:
                sample_counts[status] += 1
            timing_ok = all(
                key in record for key in (
                    "started_monotonic_sec", "finished_monotonic_sec", "evaluation_sec"
                )
            ) and all(value is None or finite_number(value) for value in (started, finished))
            if timing_ok and started is not None and finished is not None:
                timing_ok = (
                    finished >= started
                    and finite_number(duration)
                    and duration == finished - started
                    and finite_number(finished - started)
                )
                if timing_ok:
                    intervals.append((started, finished))
            elif timing_ok:
                timing_ok = (
                    finished is None
                    and duration is None
                    and status in (STATUS_CANCELLED, STATUS_TIMED_OUT)
                )
            if not timing_ok:
                valid_intervals = False
                issue("invalid_task_timing", f"task record {index} has invalid timing")
        if released is not None and (
            len(orders) != len(records)
            or orders != list(range(max(0, released - len(records)), released))
        ):
            issue("nondeterministic_admission_order", "task records are not the released suffix")

    if isinstance(counts, Mapping):
        for status, sample_count in sample_counts.items():
            total = _count(counts.get(status))
            if total is None or sample_count > total:
                issue("count_mismatch", "retained statuses do not reconcile with totals")
                break

    if valid_intervals and isinstance(overlap, Mapping) and overlap.get("schema") == (
        INTERVAL_OVERLAP_SCHEMA
    ):
        try:
            expected = interval_overlap_summary(intervals)
            whole_pairs = _count(report.get("overlapping_pair_count"))
            if (
                whole_pairs is None
                or whole_pairs < expected["overlapping_pair_count"]
                or (max_running is not None and max_running < expected["max_concurrency"])
            ):
                issue("count_mismatch", "whole-run overlap counters are below retained evidence")
            fields = ("interval_count", "max_concurrency", "overlapping_pair_count")
            lengths = ("interval_sum", "union_length", "compression_ratio")
            if any(_count(overlap.get(name)) != expected[name] for name in fields) or any(
                (overlap.get(name) is not None if expected[name] is None else
                 not finite_number(overlap.get(name)) or overlap.get(name) != expected[name])
                for name in lengths
            ) or any(not finite_number(expected[name]) for name in lengths[:2]):
                issue("invalid_interval_overlap", "interval summary does not match task records")
        except (ValueError, OverflowError):
            issue("invalid_task_timing", "task intervals cannot be summarized")

    coordinator = report.get("coordinator")
    if not isinstance(coordinator, Mapping) or coordinator.get("schema") != (
        ASYNC_COORDINATOR_SCHEMA
    ):
        issue("invalid_coordinator", "coordinator snapshot is missing")
    else:
        admission = coordinator.get("admission_order")
        if not isinstance(admission, list) or admission != list(range(len(admission))):
            issue(
                "nondeterministic_admission_order",
                "coordinator admissions must follow submission order",
            )
        if workers and (_count(coordinator.get("max_running_observed")) or 0) > workers:
            issue("worker_bound_exceeded", "coordinator ran more jobs than workers")
        if capacity and (_count(coordinator.get("max_queue_depth_observed")) or 0) > capacity:
            issue("queue_bound_exceeded", "coordinator queue exceeded its capacity")
        if coordinator.get("queued_count") != 0 or coordinator.get("running_count") != 0:
            issue("work_still_running", "coordinator still has queued or running jobs")
        if submitted is not None and coordinator.get("submitted_count") != submitted:
            issue("count_mismatch", "coordinator and controller disagree on submissions")
    return {"schema": ASYNC_EVALUATION_CONTROLLER_SCHEMA, "ok": not issues, "issues": issues}
