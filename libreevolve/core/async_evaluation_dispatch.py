"""Synchronous dispatch of candidate evaluations through the async controller.

:class:`~libreevolve.core.evaluation_window.AsyncEvaluationWindow` and
:class:`~libreevolve.core.lookahead.CrossGenerationLookahead` run on the run
loop's calling thread, which is not an asyncio event loop. They used to drive a
:class:`~libreevolve.core.async_coordinator.BoundedEvaluationCoordinator`
directly. :class:`ControllerEvaluationDispatcher` keeps that coordinator-shaped,
blocking interface (``start``, ``submit``, ``cancel``, ``collect``, ``close``,
``snapshot``) but sends every call through one
:class:`~libreevolve.core.async_evaluator.AsyncCandidateEvaluationController`,
which runs on a private event loop in one daemon thread. The controller still
wraps exactly one coordinator, so worker threads, the bounded queue, receipt
checks and in-order release are unchanged; the controller adds its in-order
release validation and interval-overlap telemetry
(``validate_async_evaluation_report``).

The dispatcher also keeps an exactly-once ledger
(:data:`ASYNC_EVALUATION_DISPATCH_LEDGER_SCHEMA`). Every dispatched candidate
ends in exactly one disposition: released to the caller, or settled by the
dispatcher at ``close``, with the coordinator status and whether the evaluator
had started. Charging follows ``core/controller_checkpoint.py``: evaluated,
failed and timed-out attempts are charged; a candidate cancelled or left
unresolved after its evaluator started is *uncertain* and charged as one
consumed evaluation (like a ``lost`` dispatch); cancelled or unresolved work
that never started is ``not_started`` and not charged. Over-dispatch beyond
the caps is refused with :class:`~libreevolve.core.async_coordinator.QueueFull`
and counted.

The cumulative ledger can be saved with :meth:`dispatch_state` while nothing is
in flight and restored with ``restore_state=`` in a later segment
(:data:`ASYNC_EVALUATION_DISPATCH_STATE_SCHEMA`).

Boundaries, stated plainly: everything runs in one local process on threads.
This is not distributed evaluation and not a security sandbox. A cancelled or
timed-out running evaluation keeps its thread until ``evaluate`` returns.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Coroutine, Mapping
from contextlib import suppress
from dataclasses import dataclass, replace
import threading
import time
from typing import Any, TypeVar

from libreevolve.core.async_coordinator import (
    STATUS_CANCELLED,
    STATUS_EVALUATED,
    STATUS_FAILED,
    STATUS_TIMED_OUT,
    CompletedEvaluation,
    EvaluateFn,
    EvaluationJob,
    EvaluationTicket,
    QueueFull,
)
from libreevolve.core.async_evaluator import (
    BACKPRESSURE_REFUSE,
    BACKPRESSURE_WAIT_FOR_QUEUE,
    AsyncCandidateEvaluationController,
)
from libreevolve.core.candidate import CandidateWorkspace
from libreevolve.core.evaluator import EvaluationResult


ASYNC_EVALUATION_DISPATCH_LEDGER_SCHEMA = (
    "libreevolve.async_evaluation_dispatch_ledger.v1"
)
ASYNC_EVALUATION_DISPATCH_STATE_SCHEMA = "libreevolve.async_evaluation_dispatch_state.v1"

DISPATCH_ASYNC_CONTROLLER = "async_candidate_evaluation_controller"
DISPATCH_DIRECT_COORDINATOR = "direct_bounded_evaluation_coordinator"
DISPATCH_MODES = (DISPATCH_ASYNC_CONTROLLER, DISPATCH_DIRECT_COORDINATOR)

# Where a dispatched candidate ended. ``released`` went back to the caller;
# ``settled_at_close`` was collected by the dispatcher when it closed;
# ``unresolved_at_close`` never reached a terminal status (a worker outlived
# its join timeout).
DISPOSITION_RELEASED = "released"
DISPOSITION_SETTLED_AT_CLOSE = "settled_at_close"
DISPOSITION_UNRESOLVED_AT_CLOSE = "unresolved_at_close"

_STATUSES = (STATUS_CANCELLED, STATUS_EVALUATED, STATUS_FAILED, STATUS_TIMED_OUT)
_CHARGED_STATUSES = (STATUS_EVALUATED, STATUS_FAILED, STATUS_TIMED_OUT)
_UNRESOLVED = "unresolved"

_LEDGER_COUNTERS = (
    "dispatched",
    "refused",
    "started",
    "charged_evaluations",
    "uncertain_evaluations_charged",
    "not_started",
)

__all__ = [
    "ASYNC_EVALUATION_DISPATCH_LEDGER_SCHEMA",
    "ASYNC_EVALUATION_DISPATCH_STATE_SCHEMA",
    "DISPATCH_ASYNC_CONTROLLER",
    "DISPATCH_DIRECT_COORDINATOR",
    "DISPATCH_MODES",
    "ControllerEvaluationDispatcher",
    "DispatchStateError",
    "empty_dispatch_ledger",
    "validate_dispatch_ledger",
    "validate_dispatch_state",
]

_T = TypeVar("_T")


class DispatchStateError(ValueError):
    """Raised for a malformed, inconsistent or non-quiescent dispatch state."""


@dataclass(frozen=True)
class _DispatchTag:
    """Carries the candidate id to the worker next to the caller's diff error."""

    candidate_id: str
    diff_error: object | None


@dataclass(frozen=True)
class _Raised:
    """A ``BaseException`` boxed so it cannot escape the private event loop."""

    error: BaseException


def _disposition_key(disposition: str, status: str) -> str:
    return f"{disposition}:{status}"


def empty_dispatch_ledger() -> dict[str, Any]:
    """A ledger with every counter at zero."""

    dispositions = {
        _disposition_key(disposition, status): 0
        for disposition in (DISPOSITION_RELEASED, DISPOSITION_SETTLED_AT_CLOSE)
        for status in _STATUSES
    }
    dispositions[_disposition_key(DISPOSITION_UNRESOLVED_AT_CLOSE, _UNRESOLVED)] = 0
    ledger: dict[str, Any] = {name: 0 for name in _LEDGER_COUNTERS}
    ledger["dispositions"] = dict(sorted(dispositions.items()))
    return ledger


def _ledger_record(counters: Mapping[str, Any], *, segments: int) -> dict[str, Any]:
    record = {
        "schema": ASYNC_EVALUATION_DISPATCH_LEDGER_SCHEMA,
        "charging_policy": (
            "evaluated_failed_timed_out_charged;"
            "cancelled_or_unresolved_after_start_uncertain_charged;"
            "never_started_not_charged"
        ),
        "segments": segments,
    }
    record.update({name: counters[name] for name in _LEDGER_COUNTERS})
    record["dispositions"] = dict(counters["dispositions"])
    record["accounted"] = sum(record["dispositions"].values())
    record["exactly_once"] = record["accounted"] == record["dispatched"]
    return record


def _count(value: object) -> int | None:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        return None
    return value


def validate_dispatch_ledger(ledger: object) -> dict[str, Any]:
    """Check a ledger record: counts are sane and every dispatch is accounted once."""

    issues: list[str] = []
    if not isinstance(ledger, Mapping):
        return {"ok": False, "issues": ["ledger_not_mapping"]}
    if ledger.get("schema") != ASYNC_EVALUATION_DISPATCH_LEDGER_SCHEMA:
        issues.append("unknown_schema")
    if not _count(ledger.get("segments")):
        issues.append("invalid_segments")
    counts = {name: _count(ledger.get(name)) for name in _LEDGER_COUNTERS}
    dispositions = ledger.get("dispositions")
    expected_keys = set(empty_dispatch_ledger()["dispositions"])
    if any(value is None for value in counts.values()):
        issues.append("invalid_counts")
    if (
        not isinstance(dispositions, Mapping)
        or set(dispositions) != expected_keys
        or any(_count(value) is None for value in dispositions.values())
    ):
        issues.append("invalid_dispositions")
    if issues:
        return {"ok": False, "issues": issues}
    assert isinstance(dispositions, Mapping)
    accounted = sum(dispositions.values())
    if _count(ledger.get("accounted")) != accounted:
        issues.append("accounted_does_not_reconcile")
    if not isinstance(ledger.get("exactly_once"), bool) or ledger.get(
        "exactly_once"
    ) != (accounted == counts["dispatched"]):
        issues.append("exactly_once_does_not_reconcile")
    if accounted != counts["dispatched"]:
        issues.append("dispatch_not_accounted_exactly_once")
    if counts["started"] > counts["dispatched"]:  # type: ignore[operator]
        issues.append("more_started_than_dispatched")
    charged_by_status = sum(
        dispositions[_disposition_key(disposition, status)]
        for disposition in (DISPOSITION_RELEASED, DISPOSITION_SETTLED_AT_CLOSE)
        for status in _CHARGED_STATUSES
    )
    necessarily_started = sum(
        dispositions[_disposition_key(disposition, status)]
        for disposition in (DISPOSITION_RELEASED, DISPOSITION_SETTLED_AT_CLOSE)
        for status in (STATUS_EVALUATED, STATUS_FAILED)
    )
    uncertain = counts["uncertain_evaluations_charged"]
    started = counts["started"]
    uncharged_statuses = accounted - charged_by_status
    if uncertain > uncharged_statuses:  # type: ignore[operator]
        issues.append("uncertain_exceeds_cancelled_or_unresolved")
    if counts["not_started"] != uncharged_statuses - uncertain:  # type: ignore[operator]
        issues.append("not_started_does_not_reconcile")
    if not uncertain + necessarily_started <= started <= uncertain + charged_by_status:  # type: ignore[operator]
        issues.append("started_does_not_reconcile")
    if (
        counts["charged_evaluations"]
        != charged_by_status + counts["uncertain_evaluations_charged"]  # type: ignore[operator]
    ):
        issues.append("charges_do_not_reconcile")
    if (
        counts["charged_evaluations"] + counts["not_started"]  # type: ignore[operator]
        != counts["dispatched"]
    ):
        issues.append("charged_plus_not_started_not_dispatched")
    return {"ok": not issues, "issues": issues}


def validate_dispatch_state(state: object) -> dict[str, Any]:
    """Validate a saved :data:`ASYNC_EVALUATION_DISPATCH_STATE_SCHEMA` record."""

    if not isinstance(state, Mapping):
        raise DispatchStateError("dispatch state must be a mapping")
    if state.get("schema") != ASYNC_EVALUATION_DISPATCH_STATE_SCHEMA:
        raise DispatchStateError("unsupported dispatch state schema")
    if state.get("dispatch") not in DISPATCH_MODES:
        raise DispatchStateError("dispatch state names an unknown dispatch mode")
    segments = _count(state.get("segments"))
    if not segments:
        raise DispatchStateError("dispatch state segments must be a positive integer")
    ledger = state.get("ledger")
    report = validate_dispatch_ledger(ledger)
    if not report["ok"]:
        raise DispatchStateError(
            "dispatch state ledger is invalid: " + ", ".join(report["issues"])
        )
    assert isinstance(ledger, Mapping)
    if ledger.get("segments") != segments:
        raise DispatchStateError("dispatch state segments disagree with its ledger")
    return dict(state)


class ControllerEvaluationDispatcher:
    """Blocking, coordinator-shaped facade over ``AsyncCandidateEvaluationController``.

    Construction matches the ``coordinator_factory`` seam of
    ``AsyncEvaluationWindow``: ``factory(evaluate, worker_count=..,
    queue_capacity=..)``. ``submit(job, block=True)`` waits for queue capacity
    but refuses (``QueueFull``) at once when the uncollected backlog is full,
    because the calling thread is the only collector; ``block=False`` refuses
    both, exactly like the coordinator.
    """

    def __init__(
        self,
        evaluate: EvaluateFn,
        *,
        worker_count: int,
        queue_capacity: int,
        max_backlog: int | None = None,
        timeout_sec: float | None = None,
        clock: Callable[[], float] = time.monotonic,
        telemetry_limit: int = 200,
        restore_state: Mapping[str, Any] | None = None,
    ) -> None:
        if not callable(evaluate):
            raise ValueError("evaluate must be callable")
        prior = None if restore_state is None else validate_dispatch_state(restore_state)
        if prior is not None and prior["dispatch"] != DISPATCH_ASYNC_CONTROLLER:
            raise DispatchStateError(
                "dispatch state was written by a different dispatch mode"
            )
        self._evaluate = evaluate
        self._controller = AsyncCandidateEvaluationController(
            self._tagged_evaluate,
            worker_count=worker_count,
            queue_capacity=queue_capacity,
            timeout_sec=timeout_sec,
            max_backlog=max_backlog,
            clock=clock,
            telemetry_limit=telemetry_limit,
        )
        self._lock = threading.Lock()
        self._started_ids: set[str] = set()
        self._in_flight: dict[str, EvaluationJob] = {}
        if prior is None:
            self._segments = 1
            self._counters = empty_dispatch_ledger()
        else:
            self._segments = int(prior["segments"]) + 1
            ledger = prior["ledger"]
            self._counters = {name: int(ledger[name]) for name in _LEDGER_COUNTERS}
            self._counters["dispositions"] = dict(ledger["dispositions"])
        self._loop: asyncio.AbstractEventLoop | None = None
        self._thread: threading.Thread | None = None
        self._entered = False
        self._closed = False
        self._final_report: dict[str, Any] | None = None
        self._entry_task: asyncio.Task[Any] | None = None
        self._loop_start_lock = threading.Lock()
        self._loop_start_cancelled = False
        self._loop_start_ready = False

    # ----------------------------------------------------------------- loop

    def _run_loop(self, loop: asyncio.AbstractEventLoop, ready: threading.Event) -> None:
        with self._loop_start_lock:
            if self._loop_start_cancelled:
                return
            asyncio.set_event_loop(loop)
            self._loop_start_ready = True
            ready.set()
        try:
            loop.run_forever()
        finally:
            loop.close()

    def _call(self, factory: Callable[[], Coroutine[Any, Any, _T]]) -> _T:
        """Run a controller coroutine on the private loop and wait for it."""

        assert self._loop is not None

        async def guarded() -> _T | _Raised:
            try:
                return await factory()
            except BaseException as exc:  # noqa: BLE001 - re-raised by the caller
                # A KeyboardInterrupt raised inside a task would escape
                # run_forever and kill the loop thread; box every exception.
                return _Raised(exc)

        outcome = asyncio.run_coroutine_threadsafe(guarded(), self._loop).result()
        if isinstance(outcome, _Raised):
            raise outcome.error
        return outcome

    def start(self) -> None:
        if self._closed:
            raise RuntimeError("controller evaluation dispatcher is closed")
        if self._entered:
            return
        entry_attempted = False

        async def enter() -> None:
            self._entry_task = asyncio.current_task()
            await self._controller.__aenter__()

        async def finish_entry_and_close() -> None:
            # Entry may still be suspended when the calling thread is interrupted.
            # Its task also boxes any entry exception in _call's guard.
            if self._entry_task is not None:
                with suppress(BaseException):
                    await self._entry_task
            try:
                await self._controller.aclose(cancel_pending=True)
            except BaseException:
                # aclose marks the controller closed before starting its executor
                # thread. No jobs were submitted, so we can join workers inline
                # even if there is no capacity to start another thread.
                self._controller._coordinator.close(cancel_pending=True)

        try:
            self._loop = asyncio.new_event_loop()
            ready = threading.Event()
            self._thread = threading.Thread(
                target=self._run_loop,
                args=(self._loop, ready),
                name="libreevolve-async-evaluation-dispatch",
                daemon=True,
            )
            self._thread.start()
            ready.wait()
            entry_attempted = True
            self._call(enter)
            self._entered = True
        except BaseException:
            self._closed = True
            self._entered = False
            # Preserve the startup exception even if cleanup fails.
            if entry_attempted:
                with suppress(BaseException):
                    self._call(finish_entry_and_close)
            with suppress(BaseException):
                self._stop_loop()
            raise

    # --------------------------------------------------------------- worker

    def _tagged_evaluate(
        self, workspace: CandidateWorkspace, tagged: object | None
    ) -> EvaluationResult:
        if not isinstance(tagged, _DispatchTag):
            raise RuntimeError("dispatched job is missing its candidate tag")
        with self._lock:
            self._started_ids.add(tagged.candidate_id)
        return self._evaluate(workspace, tagged.diff_error)

    # ------------------------------------------------------------ submission

    def submit(
        self, job: EvaluationJob, *, block: bool = True, timeout: float | None = None
    ) -> EvaluationTicket:
        """Dispatch ``job``; see the class docstring for refusal rules."""

        if not isinstance(job, EvaluationJob):
            raise ValueError("job must be an EvaluationJob")
        if timeout is not None:
            raise ValueError("the controller dispatcher does not support submit timeouts")
        self.start()
        tagged = replace(job, diff_error=_DispatchTag(job.candidate_id, job.diff_error))
        mode = BACKPRESSURE_WAIT_FOR_QUEUE if block else BACKPRESSURE_REFUSE
        try:
            ticket = self._call(lambda: self._controller.submit(tagged, backpressure=mode))
        except QueueFull:
            self._counters["refused"] += 1
            raise
        self._in_flight[job.candidate_id] = job
        self._counters["dispatched"] += 1
        return ticket

    def cancel(self, sequence: int) -> bool:
        return self._controller.cancel(sequence)

    # ------------------------------------------------------------ collection

    def collect(
        self, *, wait: bool = False, timeout: float | None = None
    ) -> list[CompletedEvaluation]:
        """Release finished evaluations in submission order (blocking)."""

        if not self._entered:
            return []
        outcomes = self._call(lambda: self._controller.collect(wait=wait, timeout=timeout))
        released: list[CompletedEvaluation] = []
        for outcome in outcomes:
            self._settle(outcome.completed, DISPOSITION_RELEASED)
            released.append(outcome.completed)
        return released

    def _settle(self, completed: CompletedEvaluation, disposition: str) -> None:
        self._in_flight.pop(completed.candidate_id, None)
        with self._lock:
            # The coordinator assigns ``worker_id`` in the same step that marks
            # a ticket running, so it is the authoritative "may have run" flag.
            started = (
                completed.worker_id is not None
                or completed.candidate_id in self._started_ids
            )
            self._started_ids.discard(completed.candidate_id)
        self._record(disposition, completed.status, started=started)

    def _record(self, disposition: str, status: str, *, started: bool) -> None:
        counters = self._counters
        counters["dispositions"][_disposition_key(disposition, status)] += 1
        if started:
            counters["started"] += 1
        if status in _CHARGED_STATUSES:
            counters["charged_evaluations"] += 1
        elif started:
            counters["charged_evaluations"] += 1
            counters["uncertain_evaluations_charged"] += 1
        else:
            counters["not_started"] += 1

    # ------------------------------------------------------------- lifecycle

    def close(
        self, *, cancel_pending: bool = False, join_timeout: float | None = 10.0
    ) -> dict[str, Any]:
        """Close the controller, settle what was never collected, stop the loop.

        The original exception of a failing ``close`` is raised after the loop
        thread is stopped and every outstanding candidate is accounted for.
        """

        if self._closed:
            return self.snapshot()
        self._closed = True
        if not self._entered:
            return self.snapshot()
        error: BaseException | None = None
        try:
            self._call(
                lambda: self._controller.aclose(
                    cancel_pending=cancel_pending, join_timeout=join_timeout
                )
            )
            try:
                leftovers = self._call(lambda: self._controller.collect(wait=False))
                for outcome in leftovers:
                    self._settle(outcome.completed, DISPOSITION_SETTLED_AT_CLOSE)
            except BaseException as exc:  # noqa: BLE001 - re-raised below
                error = exc
        except BaseException as exc:  # noqa: BLE001 - re-raised below
            error = exc
        finally:
            for candidate_id in list(self._in_flight):
                self._in_flight.pop(candidate_id)
                with self._lock:
                    started = candidate_id in self._started_ids
                    self._started_ids.discard(candidate_id)
                self._record(DISPOSITION_UNRESOLVED_AT_CLOSE, _UNRESOLVED, started=started)
            self._final_report = self._controller.snapshot()
            self._stop_loop()
        if error is not None:
            raise error
        return self.snapshot()

    def _stop_loop(self) -> None:
        loop, thread = self._loop, self._thread
        if loop is None:
            return
        with self._loop_start_lock:
            self._loop_start_cancelled = True
            closed_early = not self._loop_start_ready
            if closed_early:
                loop.close()
                # A launch interrupted inside Thread.start can still be in
                # threading's limbo before the identifier is published. The
                # gate makes even a later arrival harmless; wait for a pending
                # launch outside the lock so it can finish and be joined.
                pending = thread is not None and (
                    thread.ident is not None or thread in threading.enumerate()
                )
            else:
                pending = False
        if closed_early:
            if pending and thread is not None:
                thread._started.wait(timeout=10.0)
                if thread.ident is not None:
                    thread.join(timeout=10.0)
            return
        try:
            asyncio.run_coroutine_threadsafe(loop.shutdown_default_executor(), loop).result(
                timeout=10.0
            )
        except Exception:  # noqa: BLE001 - a stuck executor thread must not mask results
            pass
        loop.call_soon_threadsafe(loop.stop)
        thread.join(timeout=10.0)

    # ------------------------------------------------------------- telemetry

    @property
    def outstanding_count(self) -> int:
        """Dispatched candidates not yet released or settled."""
        return len(self._in_flight)

    def snapshot(self) -> dict[str, Any]:
        """The underlying coordinator snapshot (coordinator-compatible)."""

        report = self._final_report or self._controller.snapshot()
        return dict(report["coordinator"])

    def controller_report(self) -> dict[str, Any]:
        """The controller report, validated once the dispatcher is closed."""

        return dict(self._final_report or self._controller.snapshot())

    def ledger(self) -> dict[str, Any]:
        """The cumulative exactly-once ledger, across restored segments."""

        return _ledger_record(self._counters, segments=self._segments)

    def dispatch_state(self) -> dict[str, Any]:
        """A resumable record of the ledger; refused while work is in flight."""

        if self._in_flight:
            raise DispatchStateError(
                "dispatch state can only be saved with no evaluation in flight"
            )
        return {
            "schema": ASYNC_EVALUATION_DISPATCH_STATE_SCHEMA,
            "dispatch": DISPATCH_ASYNC_CONTROLLER,
            "segments": self._segments,
            "ledger": self.ledger(),
        }

    def telemetry(self) -> dict[str, Any]:
        """Telemetry block that window and lookahead add to their own records."""

        report = self.controller_report()
        return {
            "dispatch": DISPATCH_ASYNC_CONTROLLER,
            "controller": report,
            "ledger": self.ledger(),
        }
