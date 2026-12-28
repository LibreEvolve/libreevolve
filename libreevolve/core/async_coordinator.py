"""Bounded asynchronous candidate-evaluation coordination.

``BoundedEvaluationCoordinator`` runs candidate evaluations on a fixed number of
local worker threads fed by a bounded queue, so proposal work in the caller's
thread can overlap evaluation. Results come back as receipts that are checked
against the ticket issued at submission (sequence, attempt token, candidate id
and workspace digest). Unknown, duplicate, stale or mismatched receipts are
rejected and recorded; they never reach the archive.

Archive admission is serialized: :meth:`BoundedEvaluationCoordinator.collect`
releases finished evaluations strictly in submission order, one at a time under
an admission lock, regardless of the order in which workers finished. The
optional ``admit`` callback (for example :func:`program_database_admitter`) is
therefore the only place shared archive state changes, and it runs in the
collecting thread.

Boundaries, stated plainly:

* Workers are local threads in one process. This is not a distributed
  evaluator and not a security sandbox; candidate code runs with whatever
  isolation the supplied ``evaluate`` callable provides.
* A timeout or cancellation of a *running* evaluation stops waiting for it and
  makes its eventual receipt stale. Python threads cannot be killed, so the
  worker slot stays occupied until ``evaluate`` returns; enforce hard limits in
  the evaluator itself (``CascadeEvaluator`` has subprocess timeouts).
* Deadlines use an injectable monotonic ``clock`` so that timeout handling is
  reproducible in tests.
"""

from __future__ import annotations

from collections import deque
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field, replace
import hashlib
import json
import math
import threading
import time
from typing import Any
import uuid

from libreevolve.core.candidate import CandidateWorkspace
from libreevolve.core.evaluator import EvaluationResult
from libreevolve.population.program import Program, validate_program_identity


ASYNC_COORDINATOR_SCHEMA = "libreevolve.bounded_async_evaluation_coordinator.v1"
MAX_ASYNC_EVALUATION_WORKERS = 64
MAX_ASYNC_EVALUATION_QUEUE_CAPACITY = 4096

STATUS_EVALUATED = "evaluated"
STATUS_FAILED = "failed"
STATUS_TIMED_OUT = "timed_out"
STATUS_CANCELLED = "cancelled"
TERMINAL_STATUSES = frozenset(
    {STATUS_EVALUATED, STATUS_FAILED, STATUS_TIMED_OUT, STATUS_CANCELLED}
)

_QUEUED = "queued"
_RUNNING = "running"
_RECEIPT_STATUSES = frozenset({STATUS_EVALUATED, STATUS_FAILED})

EvaluateFn = Callable[[CandidateWorkspace, object | None], EvaluationResult]


class QueueFull(RuntimeError):
    """Raised when a submission would exceed the queue or admission backlog bound."""


class CoordinatorClosed(RuntimeError):
    """Raised when work is submitted to a closed coordinator."""


def workspace_digest(workspace: CandidateWorkspace) -> str:
    """Return a SHA-256 digest of a workspace's canonical record."""

    if not isinstance(workspace, CandidateWorkspace):
        raise ValueError("workspace must be a CandidateWorkspace")
    data = json.dumps(
        workspace.to_dict(),
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    ).encode("utf-8")
    return hashlib.sha256(data).hexdigest()


@dataclass(frozen=True)
class EvaluationJob:
    """One candidate to evaluate; ``candidate_id`` must be unique per coordinator."""

    candidate_id: str
    workspace: CandidateWorkspace
    diff_error: object | None = None
    context: Mapping[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        validate_program_identity(self.candidate_id)
        if not isinstance(self.workspace, CandidateWorkspace):
            raise ValueError("EvaluationJob.workspace must be a CandidateWorkspace")
        if not isinstance(self.context, Mapping):
            raise ValueError("EvaluationJob.context must be a mapping")


@dataclass(frozen=True)
class EvaluationTicket:
    """Identity issued for a submitted job; receipts must match it exactly."""

    sequence: int
    candidate_id: str
    workspace_sha256: str
    attempt_token: str
    local_only: bool = False


@dataclass(frozen=True)
class EvaluationReceipt:
    """A worker's report for one ticket."""

    sequence: int
    candidate_id: str
    workspace_sha256: str
    attempt_token: str
    status: str
    worker_id: str
    result: EvaluationResult | None = None
    error_type: str | None = None


@dataclass(frozen=True)
class ReceiptDecision:
    accepted: bool
    reason: str
    sequence: object = None


@dataclass(frozen=True)
class CompletedEvaluation:
    """A terminal job released by :meth:`BoundedEvaluationCoordinator.collect`."""

    sequence: int
    candidate_id: str
    job: EvaluationJob
    status: str
    result: EvaluationResult | None
    worker_id: str | None
    error_type: str | None
    admission_order: int
    admission: dict | None = None


@dataclass
class _Ticket:
    ticket: EvaluationTicket
    job: EvaluationJob
    state: str = _QUEUED
    started_at: float | None = None
    receipt: EvaluationReceipt | None = None
    failure: BaseException | None = None
    worker_id: str | None = None


def _positive_int(name: str, value: object, *, maximum: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or not 1 <= value <= maximum:
        raise ValueError(f"{name} must be an integer between 1 and {maximum}")
    return value


class BoundedEvaluationCoordinator:
    """Overlap evaluations on bounded local workers; admit results in order."""

    def __init__(
        self,
        evaluate: EvaluateFn,
        *,
        worker_count: int,
        queue_capacity: int,
        admit: Callable[[CompletedEvaluation], dict] | None = None,
        timeout_sec: float | None = None,
        clock: Callable[[], float] = time.monotonic,
        max_backlog: int | None = None,
    ) -> None:
        if not callable(evaluate):
            raise ValueError("evaluate must be callable")
        if admit is not None and not callable(admit):
            raise ValueError("admit must be callable or None")
        if not callable(clock):
            raise ValueError("clock must be callable")
        self._worker_count = _positive_int(
            "worker_count", worker_count, maximum=MAX_ASYNC_EVALUATION_WORKERS
        )
        self._queue_capacity = _positive_int(
            "queue_capacity", queue_capacity, maximum=MAX_ASYNC_EVALUATION_QUEUE_CAPACITY
        )
        if max_backlog is None:
            max_backlog = self._queue_capacity + self._worker_count
        self._max_backlog = _positive_int(
            "max_backlog",
            max_backlog,
            maximum=MAX_ASYNC_EVALUATION_QUEUE_CAPACITY + MAX_ASYNC_EVALUATION_WORKERS,
        )
        if self._max_backlog < self._worker_count:
            raise ValueError("max_backlog must be at least worker_count")
        if timeout_sec is not None and (
            isinstance(timeout_sec, bool)
            or not isinstance(timeout_sec, (int, float))
            or not math.isfinite(timeout_sec)
            or timeout_sec <= 0
        ):
            raise ValueError("timeout_sec must be a positive finite number or None")
        self._evaluate = evaluate
        self._admit = admit
        self._timeout_sec = None if timeout_sec is None else float(timeout_sec)
        self._clock = clock

        self._cv = threading.Condition()
        self._admission_lock = threading.Lock()
        self._threads: list[threading.Thread] = []
        self._started = False
        self._stopping = False
        self._closed = False

        self._tickets: dict[int, _Ticket] = {}
        self._candidate_ids: set[str] = set()
        self._queue: deque[int] = deque()
        self._admission_queue: deque[int] = deque()
        self._next_sequence = 0
        self._running = 0
        self._max_running = 0
        self._max_queue_depth = 0
        self._completion_order: list[int] = []
        self._admission_order: list[int] = []
        self._status_counts = {status: 0 for status in sorted(TERMINAL_STATUSES)}
        self._rejections: list[dict[str, Any]] = []
        self._carryover: list[CompletedEvaluation] = []
        self._worker_completed: dict[str, int] = {}

    # ------------------------------------------------------------------ lifecycle

    def start(self) -> None:
        cleanup_needed = False
        try:
            with self._cv:
                if self._closed or self._stopping:
                    raise CoordinatorClosed("evaluation coordinator is closed")
                if self._started:
                    return
                try:
                    for index in range(self._worker_count):
                        worker_id = f"evaluator:local:{index:03d}"
                        self._worker_completed[worker_id] = 0
                        thread = threading.Thread(
                            target=self._worker_main,
                            args=(worker_id,),
                            name=f"libreevolve-eval-worker-{index:03d}",
                            daemon=True,
                        )
                        try:
                            thread.start()
                        except BaseException:
                            # A custom start implementation may raise after starting.
                            if thread.ident is not None:
                                self._threads.append(thread)
                            raise
                        self._threads.append(thread)
                    self._started = True
                except BaseException:
                    cleanup_needed = True
                    self._stopping = True
                    self._cv.notify_all()
                    raise
        except BaseException:
            # Workers need the condition to observe stopping and exit. Do not
            # mask the startup exception if cleanup itself fails.
            if cleanup_needed:
                for thread in self._threads:
                    try:
                        thread.join()
                    except BaseException:
                        pass
            raise

    def __enter__(self) -> "BoundedEvaluationCoordinator":
        self.start()
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.close(cancel_pending=exc_type is not None)

    def close(
        self,
        *,
        cancel_pending: bool = False,
        join_timeout: float | None = 10.0,
    ) -> dict[str, Any]:
        """Stop accepting work, let workers finish, and return a snapshot.

        With ``cancel_pending`` every queued or running ticket is cancelled first;
        otherwise queued work is still evaluated. Results that were not yet
        collected stay collectable after close.
        """

        with self._cv:
            self._stopping = True
            if cancel_pending:
                for sequence, record in self._tickets.items():
                    if record.state in (_QUEUED, _RUNNING):
                        self._cancel_locked(sequence)
            self._cv.notify_all()
        for thread in self._threads:
            thread.join(timeout=join_timeout)
        alive = [thread.name for thread in self._threads if thread.is_alive()]
        with self._cv:
            if not alive:
                self._closed = True
        if alive:
            raise RuntimeError(
                "evaluation workers did not stop within join_timeout: " + ", ".join(alive)
            )
        return self.snapshot()

    # ----------------------------------------------------------------- submission

    def submit(
        self,
        job: EvaluationJob,
        *,
        block: bool = True,
        timeout: float | None = None,
    ) -> EvaluationTicket:
        """Queue ``job`` and return its ticket.

        Waits for queue capacity when ``block`` is true (up to ``timeout``
        seconds). Raises :class:`QueueFull` when the queue stays full, or at once
        when the uncollected backlog is at ``max_backlog``: only ``collect`` can
        shrink the backlog, so waiting for it in the submitting thread would
        deadlock.
        """

        if not isinstance(job, EvaluationJob):
            raise ValueError("job must be an EvaluationJob")
        digest = workspace_digest(job.workspace)
        self.start()
        deadline = None if timeout is None else time.monotonic() + max(0.0, timeout)
        with self._cv:
            while True:
                if self._stopping or self._closed:
                    raise CoordinatorClosed("evaluation coordinator is closed")
                if job.candidate_id in self._candidate_ids:
                    raise ValueError(
                        f"duplicate candidate_id {job.candidate_id!r} in evaluation coordinator"
                    )
                if len(self._admission_queue) >= self._max_backlog:
                    raise QueueFull("admission backlog is full; collect results first")
                if len(self._queue) < self._queue_capacity:
                    break
                if not block:
                    raise QueueFull("evaluation queue is full")
                remaining = None if deadline is None else deadline - time.monotonic()
                if remaining is not None and remaining <= 0:
                    raise QueueFull("evaluation queue stayed full until timeout")
                self._cv.wait(remaining)
            sequence = self._next_sequence
            self._next_sequence += 1
            ticket = EvaluationTicket(
                sequence=sequence,
                candidate_id=job.candidate_id,
                workspace_sha256=digest,
                attempt_token=uuid.uuid4().hex,
                local_only=job.diff_error is not None,
            )
            self._tickets[sequence] = _Ticket(ticket=ticket, job=job)
            self._candidate_ids.add(job.candidate_id)
            self._queue.append(sequence)
            self._admission_queue.append(sequence)
            self._max_queue_depth = max(self._max_queue_depth, len(self._queue))
            self._cv.notify_all()
            return ticket

    def cancel(self, sequence: int) -> bool:
        """Cancel a queued or running ticket. Returns whether its state changed."""

        with self._cv:
            record = self._tickets.get(sequence)
            if record is None or record.state not in (_QUEUED, _RUNNING):
                return False
            self._cancel_locked(sequence)
            self._cv.notify_all()
            return True

    def _cancel_locked(self, sequence: int) -> None:
        record = self._tickets[sequence]
        if record.state == _QUEUED:
            self._queue.remove(sequence)
        self._finish_locked(record, STATUS_CANCELLED)

    # ------------------------------------------------------------------- receipts

    def deliver(self, receipt: object) -> ReceiptDecision:
        """Accept external receipts only for jobs without a mutation error."""

        with self._cv:
            decision = self._deliver_locked(receipt)
            self._cv.notify_all()
            return decision

    def _deliver_locked(
        self, receipt: object, failure: BaseException | None = None, *, local: bool = False
    ) -> ReceiptDecision:
        reason = self._receipt_rejection_reason(receipt, local=local)
        if reason is not None:
            sequence = getattr(receipt, "sequence", None)
            self._rejections.append(
                {
                    "reason": reason,
                    "sequence": sequence if isinstance(sequence, int) else None,
                    "candidate_id": (
                        receipt.candidate_id
                        if isinstance(receipt, EvaluationReceipt)
                        and isinstance(receipt.candidate_id, str)
                        else None
                    ),
                    "worker_id": (
                        receipt.worker_id
                        if isinstance(receipt, EvaluationReceipt)
                        and isinstance(receipt.worker_id, str)
                        else None
                    ),
                }
            )
            return ReceiptDecision(False, reason, sequence)
        assert isinstance(receipt, EvaluationReceipt)
        record = self._tickets[receipt.sequence]
        record.receipt = receipt
        record.failure = failure
        record.worker_id = receipt.worker_id
        self._completion_order.append(receipt.sequence)
        self._finish_locked(record, receipt.status)
        return ReceiptDecision(True, "accepted", receipt.sequence)

    def _receipt_rejection_reason(self, receipt: object, *, local: bool) -> str | None:
        if not isinstance(receipt, EvaluationReceipt):
            return "invalid_receipt"
        if (
            isinstance(receipt.sequence, bool)
            or not isinstance(receipt.sequence, int)
            or not isinstance(receipt.status, str)
            or receipt.status not in _RECEIPT_STATUSES
            or not isinstance(receipt.worker_id, str)
            or not receipt.worker_id
        ):
            return "invalid_receipt"
        if receipt.status == STATUS_EVALUATED and not isinstance(
            receipt.result, EvaluationResult
        ):
            return "invalid_receipt"
        if receipt.status == STATUS_FAILED and receipt.result is not None:
            return "invalid_receipt"
        record = self._tickets.get(receipt.sequence)
        if record is None:
            return "unknown_sequence"
        ticket = record.ticket
        if receipt.attempt_token != ticket.attempt_token:
            return "attempt_token_mismatch"
        if (
            receipt.candidate_id != ticket.candidate_id
            or receipt.workspace_sha256 != ticket.workspace_sha256
        ):
            return "identity_mismatch"
        if record.state == STATUS_CANCELLED:
            return "stale_cancelled"
        if record.state == STATUS_TIMED_OUT:
            return "stale_timed_out"
        if record.state in _RECEIPT_STATUSES:
            return "duplicate_receipt"
        if record.state == _QUEUED:
            return "not_started"
        if ticket.local_only and not local:
            return "local_only"
        return None

    def _finish_locked(self, record: _Ticket, status: str) -> None:
        record.state = status
        self._status_counts[status] += 1

    # -------------------------------------------------------------------- workers

    def _worker_main(self, worker_id: str) -> None:
        while True:
            with self._cv:
                while not self._queue and not self._stopping:
                    self._cv.wait()
                if not self._queue:
                    return
                sequence = self._queue.popleft()
                record = self._tickets[sequence]
                record.state = _RUNNING
                record.started_at = self._clock()
                record.worker_id = worker_id
                self._running += 1
                self._max_running = max(self._max_running, self._running)
                ticket = record.ticket
                job = record.job
                self._cv.notify_all()
            failure: BaseException | None = None
            result: EvaluationResult | None = None
            try:
                value = self._evaluate(job.workspace, job.diff_error)
                if not isinstance(value, EvaluationResult):
                    raise TypeError("evaluate must return EvaluationResult")
                result = value
            except BaseException as exc:  # recorded and re-raised by collect()
                failure = exc
            receipt = EvaluationReceipt(
                sequence=ticket.sequence,
                candidate_id=ticket.candidate_id,
                workspace_sha256=ticket.workspace_sha256,
                attempt_token=ticket.attempt_token,
                status=STATUS_EVALUATED if failure is None else STATUS_FAILED,
                worker_id=worker_id,
                result=result,
                error_type=None if failure is None else type(failure).__name__,
            )
            with self._cv:
                self._running -= 1
                self._worker_completed[worker_id] += 1
                self._deliver_locked(receipt, failure, local=True)
                self._cv.notify_all()

    # ------------------------------------------------------------------ admission

    def expire_overdue(self) -> list[int]:
        """Mark running tickets past ``timeout_sec`` as timed out."""

        with self._cv:
            expired = self._expire_locked()
            if expired:
                self._cv.notify_all()
            return expired

    def _expire_locked(self) -> list[int]:
        if self._timeout_sec is None:
            return []
        now = self._clock()
        expired = []
        for sequence, record in self._tickets.items():
            if (
                record.state == _RUNNING
                and record.started_at is not None
                and now - record.started_at >= self._timeout_sec
            ):
                self._finish_locked(record, STATUS_TIMED_OUT)
                expired.append(sequence)
        return expired

    def collect(
        self,
        *,
        wait: bool = False,
        timeout: float | None = None,
    ) -> list[CompletedEvaluation]:
        """Release terminal evaluations in submission order.

        Only the contiguous prefix of finished tickets is released; a slow
        early job holds back later ones. ``admit`` is called for each
        ``evaluated`` job, serially and in order. With ``wait`` the call blocks
        (up to ``timeout`` seconds) until at least one job is released or no
        work is outstanding. A ``BaseException`` that is not an ``Exception``
        raised by ``evaluate`` (for example ``KeyboardInterrupt``) is re-raised
        unchanged when its job is reached. If ``admit`` raises, that job stays
        at the head and the original exception propagates; jobs this call had
        already released are returned by the next call.
        """

        deadline = None if timeout is None else time.monotonic() + max(0.0, timeout)
        with self._admission_lock:
            # Items admitted before an earlier call raised are returned first.
            released = self._carryover
            self._carryover = []
            try:
                self._collect_into(released, wait=wait, deadline=deadline)
            except BaseException:
                self._carryover = released
                raise
            return released

    def _collect_into(
        self,
        released: list[CompletedEvaluation],
        *,
        wait: bool,
        deadline: float | None,
    ) -> None:
        while True:
            with self._cv:
                self._expire_locked()
                head = self._head_terminal_locked()
                if head is None:
                    if released or not wait or not self._admission_queue:
                        return
                    remaining = None if deadline is None else deadline - time.monotonic()
                    if remaining is not None and remaining <= 0:
                        return
                    poll = remaining
                    if self._timeout_sec is not None:
                        # Real-clock poll so injected clocks can expire tickets.
                        poll = 0.05 if poll is None else min(poll, 0.05)
                    self._cv.wait(poll)
                    continue
                record = head
                admission_order = len(self._admission_order)
            completed = self._completed_from(record, admission_order)
            failure = record.failure
            if (
                completed.status == STATUS_FAILED
                and failure is not None
                and not isinstance(failure, Exception)
            ):
                self._pop_head(record)
                raise failure
            admission = None
            if completed.status == STATUS_EVALUATED and self._admit is not None:
                admission = self._admit(completed)
            # admit() has run, so the job leaves the head even if its return
            # value is malformed: retrying would admit it twice.
            self._pop_head(record)
            if admission is not None and not isinstance(admission, dict):
                released.append(completed)
                raise TypeError("admit must return a dict or None")
            released.append(replace(completed, admission=admission))

    def _head_terminal_locked(self) -> _Ticket | None:
        if not self._admission_queue:
            return None
        record = self._tickets[self._admission_queue[0]]
        if record.state in TERMINAL_STATUSES:
            return record
        return None

    def _pop_head(self, record: _Ticket) -> None:
        with self._cv:
            popped = self._admission_queue.popleft()
            assert popped == record.ticket.sequence
            self._admission_order.append(popped)
            self._cv.notify_all()

    @staticmethod
    def _completed_from(record: _Ticket, admission_order: int) -> CompletedEvaluation:
        receipt = record.receipt if record.state in _RECEIPT_STATUSES else None
        if record.state == STATUS_TIMED_OUT:
            error_type: str | None = "TimeoutError"
        elif receipt is not None:
            error_type = receipt.error_type
        else:
            error_type = None
        return CompletedEvaluation(
            sequence=record.ticket.sequence,
            candidate_id=record.ticket.candidate_id,
            job=record.job,
            status=record.state,
            result=None if receipt is None else receipt.result,
            worker_id=record.worker_id,
            error_type=error_type,
            admission_order=admission_order,
        )

    # ------------------------------------------------------------------ telemetry

    def snapshot(self) -> dict[str, Any]:
        with self._cv:
            queued = len(self._queue)
            return {
                "schema": ASYNC_COORDINATOR_SCHEMA,
                "execution_model": "local_threads_single_process",
                "distributed": False,
                "security_sandbox": False,
                "closed": self._closed,
                "worker_count": self._worker_count,
                "queue_capacity": self._queue_capacity,
                "max_backlog": self._max_backlog,
                "timeout_sec": self._timeout_sec,
                "submitted_count": self._next_sequence,
                "queued_count": queued,
                "running_count": self._running,
                "max_running_observed": self._max_running,
                "max_queue_depth_observed": self._max_queue_depth,
                "status_counts": dict(self._status_counts),
                "pending_admission_count": len(self._admission_queue),
                "completion_order": list(self._completion_order),
                "admission_order": list(self._admission_order),
                "admission_policy": "increasing_submission_order",
                "rejected_receipts": [dict(item) for item in self._rejections],
                "worker_completed": dict(sorted(self._worker_completed.items())),
            }


def program_database_admitter(
    database: Any,
    build_program: Callable[[CompletedEvaluation], Program] | None = None,
    *,
    threshold: float = 0.0,
) -> Callable[[CompletedEvaluation], dict]:
    """Return an ``admit`` callback that offers results to ``ProgramDatabase.admit``.

    The default builder mirrors the serial loop: workspace files, fitness,
    metrics and ``EvaluationResult.to_dict()`` go onto a ``Program`` whose id is
    the job's candidate id; ``job.context`` may carry ``generation``,
    ``parent_id``, ``lineage`` and ``metadata``.
    """

    if not callable(getattr(database, "admit", None)):
        raise ValueError("database must provide admit(program, threshold)")
    builder = build_program or program_from_completed

    def admit(completed: CompletedEvaluation) -> dict:
        program = builder(completed)
        if not isinstance(program, Program):
            raise TypeError("build_program must return a Program")
        if program.id != completed.candidate_id:
            raise ValueError("built program id must match the evaluated candidate_id")
        return database.admit(program, threshold=threshold)

    return admit


def program_from_completed(completed: CompletedEvaluation) -> Program:
    """Build a ``Program`` from an evaluated job (see ``program_database_admitter``)."""

    if completed.status != STATUS_EVALUATED or completed.result is None:
        raise ValueError("only evaluated jobs can become programs")
    result = completed.result
    workspace = completed.job.workspace
    context = completed.job.context
    metadata = dict(context.get("metadata", {}))
    metadata["async_evaluation"] = {
        "sequence": completed.sequence,
        "admission_order": completed.admission_order,
        "worker_id": completed.worker_id,
    }
    return Program(
        id=completed.candidate_id,
        code=workspace.code,
        files=dict(workspace.files),
        primary_file=workspace.primary_file,
        allowed_reserved_paths=workspace.allowed_reserved_paths,
        static_files=workspace.static_files,
        fitness=result.fitness,
        generation=context.get("generation", 0),
        parent_id=context.get("parent_id"),
        lineage=list(context.get("lineage", [])),
        metrics=result.metrics,
        evaluation=result.to_dict(),
        metadata=metadata,
    )
