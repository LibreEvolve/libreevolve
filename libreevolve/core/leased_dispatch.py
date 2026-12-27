"""A parent-owned, bounded coordinator backed by leased spawn processes.

Pass a module-level ``process_evaluate(workspace, diff_error)`` separately from
 the window's local callback. Only evaluation inputs cross the process boundary.
The dispatch allowance includes every retry, including uncertain attempts. The
caller must consume uncertain charges and update its own budget before creating
another coordinator. This adapter does not select a window or update RunBudget.
"""
from __future__ import annotations

from collections import deque
from dataclasses import dataclass
import pickle
import time
from typing import Any, Callable
import uuid

from libreevolve.core.async_coordinator import (
    ASYNC_COORDINATOR_SCHEMA, MAX_ASYNC_EVALUATION_QUEUE_CAPACITY,
    MAX_ASYNC_EVALUATION_WORKERS, STATUS_CANCELLED, STATUS_EVALUATED,
    STATUS_FAILED, TERMINAL_STATUSES, CompletedEvaluation, CoordinatorClosed,
    EvaluationJob, EvaluationTicket, QueueFull, workspace_digest,
)
from libreevolve.core.evaluation_window import _TaggedDiffError
from libreevolve.core.evaluator import EvaluationResult
from libreevolve.core.worker_pool import (
    ProcessWorkerPool, WorkerLeaseManager, WorkerPoolExhausted, WorkerTask,
    validate_worker_pool_report,
)


@dataclass(frozen=True)
class _ProcessEvaluator:
    evaluate: Callable[..., EvaluationResult]

    def __call__(self, task: WorkerTask) -> EvaluationResult:
        workspace, diff_error = task.payload
        result = self.evaluate(workspace, diff_error)
        if not isinstance(result, EvaluationResult):
            raise TypeError('evaluate must return EvaluationResult')
        return result


@dataclass
class _Record:
    ticket: EvaluationTicket
    job: EvaluationJob
    payload: Any
    submitted: bool = False
    status: str | None = None
    result: EvaluationResult | None = None
    worker_id: str | None = None
    error_type: str | None = None


class LeasedEvaluationCoordinator:
    """Direct-window coordinator; all methods run on its owning parent thread.

    ``evaluate`` is the window callback and intentionally stays in the parent.
    ``process_evaluate`` must be importable by spawned workers. Cancellation of
    an active task stops its delivery, but does not interrupt the process; its
    physical attempt (and any recovery) remains accounted for by the pool.
    """

    def __init__(self, evaluate: Callable, *, process_evaluate: Callable,
                 worker_count: int, queue_capacity: int, max_dispatches: int,
                 ttl_seconds: float, heartbeat_interval_seconds: float,
                 max_attempts_per_item: int = 2, max_respawns: int | None = None,
                 max_lease_lifetime_seconds: float | None = None,
                 journal_path: str | None = None) -> None:
        if not callable(evaluate) or not callable(process_evaluate):
            raise ValueError('evaluators must be callable')
        for name, value, maximum in (('worker_count', worker_count, MAX_ASYNC_EVALUATION_WORKERS),
                                     ('queue_capacity', queue_capacity, MAX_ASYNC_EVALUATION_QUEUE_CAPACITY)):
            if type(value) is not int or not 1 <= value <= maximum:
                raise ValueError(f'invalid {name}')
        try:
            pickle.dumps(_ProcessEvaluator(process_evaluate))
        except Exception as exc:
            raise ValueError('process_evaluate must be spawn-picklable') from exc
        self._manager = WorkerLeaseManager(ttl_seconds=ttl_seconds,
            max_attempts_per_item=max_attempts_per_item, max_dispatches=max_dispatches,
            max_lease_lifetime_seconds=max_lease_lifetime_seconds, journal_path=journal_path)
        self._pool = ProcessWorkerPool(_ProcessEvaluator(process_evaluate), manager=self._manager,
            workers=worker_count, heartbeat_interval_seconds=heartbeat_interval_seconds,
            max_respawns=max_respawns, on_admit=self._on_result)
        self._worker_count, self._queue_capacity = worker_count, queue_capacity
        self._records: list[_Record] = []
        self._ids: set[str] = set()
        self._pending: deque[int] = deque()
        self._next_release = 0
        self._closed = False
        self._started = False
        self._uncertain_taken = 0
        self._completion_order: list[int] = []
        self._admission_order: list[int] = []
        self._max_running = 0

    def start(self) -> None:
        if self._closed:
            raise CoordinatorClosed('evaluation coordinator is closed')
        if not self._started:
            self._pool.start()
            self._started = True

    def submit(self, job: EvaluationJob, *, block: bool = True,
               timeout: float | None = None) -> EvaluationTicket:
        if self._closed:
            raise CoordinatorClosed('evaluation coordinator is closed')
        if not isinstance(job, EvaluationJob):
            raise ValueError('job must be an EvaluationJob')
        if job.candidate_id in self._ids:
            raise ValueError('duplicate candidate_id')
        if len(self._records) - self._next_release >= self._worker_count + self._queue_capacity:
            raise QueueFull('admission backlog is full; collect results first')
        diff = job.diff_error.diff_error if isinstance(job.diff_error, _TaggedDiffError) else job.diff_error
        payload = (job.workspace, diff)
        try:
            pickle.dumps(payload)
        except Exception as exc:
            raise ValueError('evaluation data must be serializable') from exc
        ticket = EvaluationTicket(len(self._records), job.candidate_id,
                                  workspace_digest(job.workspace), uuid.uuid4().hex)
        self._records.append(_Record(ticket, job, payload))
        self._ids.add(job.candidate_id)
        self._pending.append(ticket.sequence)
        return ticket

    def cancel(self, sequence: int) -> bool:
        if type(sequence) is not int or not 0 <= sequence < len(self._records):
            return False
        record = self._records[sequence]
        if record.status is not None:
            return False
        record.status = STATUS_CANCELLED
        if not record.submitted:
            self._pending.remove(sequence)
        self._completion_order.append(sequence)
        return True

    def _on_result(self, work_id: str, status: str, result: Any, admission: int) -> None:
        record = self._records[int(work_id)]
        if record.status is not None:
            return
        events = self._manager.events
        record.worker_id = next((e['worker_id'] for e in reversed(events)
                                 if e['kind'] == 'result_admitted' and e['work_id'] == work_id), None)
        if status == STATUS_EVALUATED and isinstance(result, EvaluationResult):
            record.status, record.result = STATUS_EVALUATED, result
        else:
            record.status = STATUS_FAILED
            record.error_type = str(result).split(':', 1)[0] if status == STATUS_FAILED else 'TypeError'
        self._completion_order.append(record.ticket.sequence)

    def _sync_lost(self) -> None:
        for work_id, reason in self._manager.report()['lost_reasons'].items():
            record = self._records[int(work_id)]
            if record.status is None:
                record.status, record.error_type = STATUS_FAILED, reason
                self._completion_order.append(record.ticket.sequence)

    def _pump(self, timeout: float) -> None:
        self.start()
        report = self._manager.report()
        occupied = report['states']['leased'] + report['states']['pending']
        while self._pending and occupied < self._worker_count:
            sequence = self._pending.popleft()
            record = self._records[sequence]
            self._manager.add(str(sequence), record.payload)
            record.submitted = True
            occupied += 1
        self._sync_lost()
        try:
            self._pool.poll(timeout)
        except WorkerPoolExhausted:
            for record in self._records:
                if record.status is None:
                    record.status, record.error_type = STATUS_FAILED, 'WorkerPoolExhausted'
                    self._completion_order.append(record.ticket.sequence)
            self._pending.clear()
        self._max_running = max(self._max_running, self._manager.report()['active_leases'])
        self._sync_lost()

    def collect(self, *, wait: bool = False, timeout: float | None = None) -> list[CompletedEvaluation]:
        deadline = None if timeout is None else time.monotonic() + max(0.0, timeout)
        released: list[CompletedEvaluation] = []
        while True:
            while self._next_release < len(self._records):
                record = self._records[self._next_release]
                if record.status is None:
                    break
                seq = self._next_release
                released.append(CompletedEvaluation(seq, record.ticket.candidate_id, record.job,
                    record.status, record.result, record.worker_id, record.error_type,
                    len(self._admission_order)))
                self._admission_order.append(seq)
                self._next_release += 1
            if released or self._next_release == len(self._records) or self._closed:
                return released
            remaining = None if deadline is None else deadline - time.monotonic()
            if remaining is not None and remaining <= 0:
                return released
            self._pump(0.0 if not wait else min(0.05, remaining) if remaining is not None else 0.05)
            if not wait:
                # Process any terminal records made available by this poll.
                wait = False
                if self._records[self._next_release].status is None:
                    return released

    def pool_report(self) -> dict[str, Any]:
        report = self._pool.report()
        validate_worker_pool_report(report)
        return report

    def take_uncertain_charges(self) -> int:
        total = self.pool_report()['uncertain_evaluations_charged']
        delta = total - self._uncertain_taken
        self._uncertain_taken = total
        return delta

    def worker_pids(self) -> dict[str, int | None]:
        return self._pool.worker_pids()

    def close(self, *, cancel_pending: bool = False, join_timeout: float | None = 10.0) -> dict[str, Any]:
        if not self._closed:
            if cancel_pending:
                for record in self._records:
                    self.cancel(record.ticket.sequence)
            else:
                while any(r.status is None for r in self._records):
                    self._pump(0.05)
            self._pool.close(join_timeout=10.0 if join_timeout is None else join_timeout)
            # Killing an active process on close leaves an uncertain attempt.
            for _, worker_id in list(self._manager.active_leases().values()):
                self._manager.revoke_worker(worker_id)
            self._closed = True
        return self.snapshot()

    def snapshot(self) -> dict[str, Any]:
        report = self.pool_report()
        counts = {status: sum(r.status == status for r in self._records) for status in sorted(TERMINAL_STATUSES)}
        return {'schema': ASYNC_COORDINATOR_SCHEMA, 'worker_count': self._worker_count,
                'queue_capacity': self._queue_capacity, 'submitted_count': len(self._records),
                'status_counts': counts, 'max_running_observed': self._max_running,
                'completion_order': list(self._completion_order),
                'admission_order': list(self._admission_order),
                'admission_policy': 'increasing_submission_order', 'rejected_receipts': [],
                'worker_pool': report}
