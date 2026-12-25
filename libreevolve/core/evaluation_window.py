"""Async candidate-evaluation window for one ``evolve()`` generation.

With ``Config.async_candidate_evaluation`` enabled, ``evolve()`` prepares each
proposal of a generation on the main thread (parent selection, prompt, LLM
call, mutation) and hands only the evaluator call to this window. The window
runs evaluations on the existing
:class:`~libreevolve.core.async_coordinator.BoundedEvaluationCoordinator`
worker threads, so evaluation of proposal ``k`` overlaps preparation of
proposal ``k + 1``.

By default every evaluation is dispatched through
:class:`~libreevolve.core.async_evaluator.AsyncCandidateEvaluationController`
(via :class:`~libreevolve.core.async_evaluation_dispatch.ControllerEvaluationDispatcher`),
which wraps that same coordinator, validates in-order release and records
interval-overlap telemetry and an exactly-once dispatch ledger. Results and
release order are identical to the direct path, which stays available as
``dispatch=DISPATCH_DIRECT_COORDINATOR`` or through an explicit
``coordinator_factory``.

Everything that mutates shared run state stays on the main thread and in
submission order:

* :meth:`AsyncEvaluationWindow.drain` releases items strictly in the order they
  were added, whatever order the workers finished in. The caller then records
  the evaluation, admits the candidate, logs failures and rewards, one item at
  a time.
* Items resolved before evaluation (evaluation-cache hits, static consistency
  rejections) are queued as already resolved and released in the same order.
* A candidate whose workspace duplicates a candidate still in flight is
  *deferred*: it is not evaluated concurrently. It is released after the
  earlier one, and the caller resolves it then, so the duplicate-work and
  evaluation caches see the same order the serial loop would.
* An ``Exception`` raised by the evaluator in a worker is re-raised unchanged
  on the main thread when its item is released; the serial loop would have
  raised the same object.

Boundaries, stated plainly: workers are local threads in one process. This is
not a distributed evaluator and not a security sandbox. A cancelled running
evaluation keeps its thread until the evaluator's own subprocess timeouts end
it.
"""

from __future__ import annotations

from collections.abc import Callable, Iterator, Mapping
from dataclasses import dataclass, field
import threading
from typing import Any

from libreevolve.core.async_evaluation_dispatch import (
    DISPATCH_ASYNC_CONTROLLER,
    DISPATCH_DIRECT_COORDINATOR,
    DISPATCH_MODES,
    ControllerEvaluationDispatcher,
)
from libreevolve.core.async_coordinator import (
    STATUS_EVALUATED,
    STATUS_FAILED,
    BoundedEvaluationCoordinator,
    CompletedEvaluation,
    EvaluationJob,
    workspace_digest,
)
from libreevolve.core.candidate import CandidateWorkspace
from libreevolve.core.evaluator import EvaluationResult


ASYNC_EVALUATION_WINDOW_SCHEMA = "libreevolve.async_evaluation_window.v1"

ITEM_RESOLVED = "resolved"
ITEM_SUBMITTED = "submitted"
ITEM_DEFERRED = "deferred"

__all__ = [
    "ASYNC_EVALUATION_WINDOW_SCHEMA",
    "ITEM_DEFERRED",
    "ITEM_RESOLVED",
    "ITEM_SUBMITTED",
    "AsyncEvaluationWindow",
    "AsyncEvaluationWindowError",
    "WindowItem",
    "validate_async_evaluation_window_snapshot",
    "workspace_dedupe_keys",
]


class AsyncEvaluationWindowError(RuntimeError):
    """Raised when the window's ordering or identity invariants break."""


@dataclass(frozen=True)
class _TaggedDiffError:
    """Carries the candidate id to the worker next to the real diff error."""

    candidate_id: str
    diff_error: object | None


@dataclass
class WindowItem:
    """One candidate in the window, released by :meth:`AsyncEvaluationWindow.drain`.

    ``payload`` is the caller's own record (the loop's prepared candidate);
    ``state`` is caller-owned pre-evaluation state that must travel with it.
    ``result`` is set for resolved items and, after release, for submitted
    items. Deferred items are released with ``result`` ``None``.
    """

    order: int
    candidate_id: str
    kind: str
    payload: Any
    state: Any = None
    result: EvaluationResult | None = None
    dedupe_keys: frozenset[str] = field(default_factory=frozenset)
    sequence: int | None = None
    worker_id: str | None = None


class AsyncEvaluationWindow:
    """Overlap candidate evaluations; release them in submission order."""

    def __init__(
        self,
        evaluate: Callable[[CandidateWorkspace, object | None], EvaluationResult],
        *,
        worker_count: int,
        queue_capacity: int,
        coordinator_factory: Callable[..., Any] | None = None,
        dispatch: str = DISPATCH_ASYNC_CONTROLLER,
        timeout_sec: float | None = None,
        restore_state: Mapping[str, Any] | None = None,
        clock: Callable[[], float] | None = None,
    ) -> None:
        """``dispatch`` picks the async controller (default) or the direct
        coordinator. An explicit ``coordinator_factory`` is used as given and
        implies the direct path. ``timeout_sec`` bounds each running
        evaluation (``None``: no timeout, as before) on ``clock`` (default
        ``time.monotonic``). ``restore_state`` is a saved
        :meth:`dispatch_state` record from an earlier segment.
        """
        if not callable(evaluate):
            raise ValueError("evaluate must be callable")
        if dispatch not in DISPATCH_MODES:
            raise ValueError(f"dispatch must be one of {DISPATCH_MODES}")
        if coordinator_factory is not None:
            dispatch = DISPATCH_DIRECT_COORDINATOR
        self._dispatch = dispatch
        self._evaluate = evaluate
        self._failures: dict[str, BaseException] = {}
        self._failures_lock = threading.Lock()
        self._dispatcher: ControllerEvaluationDispatcher | None = None
        if dispatch == DISPATCH_ASYNC_CONTROLLER:
            self._dispatcher = ControllerEvaluationDispatcher(
                self._evaluate_recording_failure,
                worker_count=worker_count,
                queue_capacity=queue_capacity,
                timeout_sec=timeout_sec,
                restore_state=restore_state,
                **({} if clock is None else {"clock": clock}),
            )
            self._coordinator: Any = self._dispatcher
        else:
            if restore_state is not None:
                raise ValueError("restore_state needs the async controller dispatch")
            factory = coordinator_factory or BoundedEvaluationCoordinator
            kwargs: dict[str, Any] = {
                "worker_count": worker_count,
                "queue_capacity": queue_capacity,
            }
            if timeout_sec is not None:
                kwargs["timeout_sec"] = timeout_sec
            if clock is not None:
                kwargs["clock"] = clock
            self._coordinator = factory(self._evaluate_recording_failure, **kwargs)
        self._items: list[WindowItem] = []
        self._next_order = 0
        self._candidate_ids: set[str] = set()
        self._released: dict[int, CompletedEvaluation] = {}
        self._started = False
        self._closed = False
        self._counts = {ITEM_RESOLVED: 0, ITEM_SUBMITTED: 0, ITEM_DEFERRED: 0}
        self._released_count = 0
        self._drain_count = 0
        self._max_in_flight = 0

    # ----------------------------------------------------------------- workers

    def _evaluate_recording_failure(
        self, workspace: CandidateWorkspace, tagged: object | None
    ) -> EvaluationResult:
        if not isinstance(tagged, _TaggedDiffError):
            raise AsyncEvaluationWindowError("window job is missing its candidate tag")
        try:
            return self._evaluate(workspace, tagged.diff_error)
        except Exception as exc:
            # The coordinator keeps only the type name; keep the object so the
            # main thread can raise exactly what the serial loop would.
            with self._failures_lock:
                self._failures[tagged.candidate_id] = exc
            raise

    # -------------------------------------------------------------- submission

    @property
    def pending_count(self) -> int:
        """Items added but not yet released."""
        return len(self._items)

    @property
    def pending_evaluation_count(self) -> int:
        """Items that may still consume an evaluator call when released."""
        return sum(1 for item in self._items if item.kind != ITEM_RESOLVED)

    def in_flight_keys(self) -> frozenset[str]:
        keys: set[str] = set()
        for item in self._items:
            if item.kind == ITEM_SUBMITTED:
                keys.update(item.dedupe_keys)
        return frozenset(keys)

    def add_resolved(
        self, candidate_id: str, payload: Any, result: EvaluationResult, *, state: Any = None
    ) -> WindowItem:
        """Queue a candidate whose result is already known."""
        if not isinstance(result, EvaluationResult):
            raise ValueError("resolved window items need an EvaluationResult")
        return self._add(ITEM_RESOLVED, candidate_id, payload, state=state, result=result)

    def add_deferred(self, candidate_id: str, payload: Any, *, state: Any = None) -> WindowItem:
        """Queue a candidate the caller will resolve when it is released."""
        return self._add(ITEM_DEFERRED, candidate_id, payload, state=state)

    def submit(
        self,
        candidate_id: str,
        payload: Any,
        workspace: CandidateWorkspace,
        diff_error: object | None,
        *,
        state: Any = None,
        dedupe_keys: frozenset[str] = frozenset(),
    ) -> WindowItem:
        """Queue ``workspace`` for evaluation on a worker thread."""
        if not self._started:
            self._coordinator.start()
            self._started = True
        item = self._add(
            ITEM_SUBMITTED,
            candidate_id,
            payload,
            state=state,
            dedupe_keys=frozenset(dedupe_keys),
        )
        ticket = self._coordinator.submit(
            EvaluationJob(
                candidate_id=candidate_id,
                workspace=workspace,
                diff_error=_TaggedDiffError(candidate_id, diff_error),
            )
        )
        item.sequence = ticket.sequence
        in_flight = sum(1 for queued in self._items if queued.kind == ITEM_SUBMITTED)
        self._max_in_flight = max(self._max_in_flight, in_flight)
        return item

    def _add(
        self,
        kind: str,
        candidate_id: str,
        payload: Any,
        *,
        state: Any,
        result: EvaluationResult | None = None,
        dedupe_keys: frozenset[str] = frozenset(),
    ) -> WindowItem:
        if self._closed:
            raise AsyncEvaluationWindowError("async evaluation window is closed")
        if not isinstance(candidate_id, str) or not candidate_id:
            raise ValueError("candidate_id must be non-empty text")
        if candidate_id in self._candidate_ids:
            raise AsyncEvaluationWindowError(
                f"candidate {candidate_id!r} was already added to the window"
            )
        self._candidate_ids.add(candidate_id)
        item = WindowItem(
            order=self._next_order,
            candidate_id=candidate_id,
            kind=kind,
            payload=payload,
            state=state,
            result=result,
            dedupe_keys=dedupe_keys,
        )
        self._next_order += 1
        self._counts[kind] += 1
        self._items.append(item)
        return item

    # ----------------------------------------------------------------- release

    def peek(self) -> WindowItem | None:
        """The next item :meth:`release_next` will return, without waiting."""
        return self._items[0] if self._items else None

    def release_next(self) -> WindowItem:
        """Release the oldest pending item, waiting for its evaluation.

        The caller must finish handling the item (record, admit, log) before
        releasing the next one: that is what keeps admission ordered.
        """
        if not self._items:
            raise AsyncEvaluationWindowError("async evaluation window has no pending items")
        item = self._items[0]
        if item.kind == ITEM_SUBMITTED:
            completed = self._wait_for(item)
            item.worker_id = completed.worker_id
            if completed.status == STATUS_FAILED:
                self._pop_released()
                raise self._failure_for(item, completed)
            if completed.status != STATUS_EVALUATED or completed.result is None:
                self._pop_released()
                raise AsyncEvaluationWindowError(
                    f"candidate {item.candidate_id!r} ended with status "
                    f"{completed.status!r}"
                )
            item.result = completed.result
        self._pop_released()
        return item

    def drain(self) -> Iterator[WindowItem]:
        """Yield every pending item in submission order (see ``release_next``)."""
        self._drain_count += 1
        while self._items:
            yield self.release_next()

    def _pop_released(self) -> None:
        self._items.pop(0)
        self._released_count += 1

    def _wait_for(self, item: WindowItem) -> CompletedEvaluation:
        assert item.sequence is not None
        while item.sequence not in self._released:
            batch = self._coordinator.collect(wait=True)
            for completed in batch:
                self._released[completed.sequence] = completed
            if not batch and item.sequence not in self._released:
                raise AsyncEvaluationWindowError(
                    "evaluation coordinator released nothing for "
                    f"candidate {item.candidate_id!r}"
                )
        completed = self._released.pop(item.sequence)
        if completed.candidate_id != item.candidate_id:
            raise AsyncEvaluationWindowError(
                "evaluation coordinator released a different candidate for "
                f"sequence {item.sequence}"
            )
        return completed

    def _failure_for(self, item: WindowItem, completed: CompletedEvaluation) -> BaseException:
        with self._failures_lock:
            failure = self._failures.pop(item.candidate_id, None)
        if failure is not None:
            return failure
        return AsyncEvaluationWindowError(
            f"evaluation of candidate {item.candidate_id!r} failed "
            f"({completed.error_type or 'unknown error'})"
        )

    # --------------------------------------------------------------- lifecycle

    def close(self, *, cancel_pending: bool = False, join_timeout: float | None = 10.0) -> None:
        """Stop the workers. With ``cancel_pending`` queued jobs are dropped."""
        if self._closed:
            return
        self._closed = True
        if self._started:
            self._coordinator.close(
                cancel_pending=cancel_pending, join_timeout=join_timeout
            )

    def snapshot(self) -> dict[str, Any]:
        coordinator = self._coordinator.snapshot()
        return {
            "schema": ASYNC_EVALUATION_WINDOW_SCHEMA,
            "execution_model": "local_threads_single_process",
            "distributed": False,
            "security_sandbox": False,
            "admission_policy": "main_thread_increasing_submission_order",
            "duplicate_policy": "defer_in_flight_duplicate_until_earlier_release",
            "worker_count": coordinator["worker_count"],
            "queue_capacity": coordinator["queue_capacity"],
            "added_count": self._next_order,
            "released_count": self._released_count,
            "pending_count": len(self._items),
            "item_counts": dict(sorted(self._counts.items())),
            "drain_count": self._drain_count,
            "max_in_flight_submissions": self._max_in_flight,
            "coordinator": {
                key: coordinator[key]
                for key in (
                    "schema",
                    "submitted_count",
                    "status_counts",
                    "max_running_observed",
                    "completion_order",
                    "admission_order",
                    "admission_policy",
                    "rejected_receipts",
                )
            },
            **self._dispatch_telemetry(),
        }

    def _dispatch_telemetry(self) -> dict[str, Any]:
        if self._dispatcher is None:
            return {}
        return {"async_candidate_evaluation_controller": self._dispatcher.telemetry()}

    @property
    def dispatch(self) -> str:
        return self._dispatch

    def dispatch_ledger(self) -> dict[str, Any] | None:
        """The exactly-once dispatch ledger (``None`` on the direct path)."""
        return None if self._dispatcher is None else self._dispatcher.ledger()

    def dispatch_state(self) -> dict[str, Any]:
        """A resumable dispatch record; refused while items are pending."""
        if self._dispatcher is None:
            raise AsyncEvaluationWindowError(
                "dispatch state needs the async controller dispatch"
            )
        if self._items:
            raise AsyncEvaluationWindowError(
                "dispatch state can only be saved once the window is drained"
            )
        return self._dispatcher.dispatch_state()


def workspace_dedupe_keys(
    workspace: CandidateWorkspace,
    *,
    ast_identity: tuple[str, str] | None = None,
) -> frozenset[str]:
    """Keys under which two in-flight candidates count as duplicate work.

    The exact workspace digest always counts; ``ast_identity``
    (canonicalizer, AST digest) adds the duplicate-work cache's normalized
    identity when that cache replays AST matches.
    """
    keys = {"workspace:" + workspace_digest(workspace)}
    if ast_identity is not None:
        keys.add(f"ast:{ast_identity[0]}:{ast_identity[1]}")
    return frozenset(keys)


def validate_async_evaluation_window_snapshot(snapshot: object) -> dict[str, Any]:
    """Check the invariants a finished window snapshot must satisfy."""
    issues: list[str] = []
    if not isinstance(snapshot, Mapping):
        return {"ok": False, "issues": ["snapshot_not_mapping"]}
    if snapshot.get("schema") != ASYNC_EVALUATION_WINDOW_SCHEMA:
        issues.append("unknown_schema")
    if snapshot.get("pending_count") != 0:
        issues.append("pending_items_not_drained")
    if snapshot.get("added_count") != snapshot.get("released_count"):
        issues.append("added_released_mismatch")
    coordinator = snapshot.get("coordinator")
    if isinstance(coordinator, Mapping):
        order = coordinator.get("admission_order")
        if not isinstance(order, list) or order != sorted(order):
            issues.append("admission_order_not_increasing")
        if coordinator.get("rejected_receipts"):
            issues.append("rejected_receipts_present")
    else:
        issues.append("coordinator_missing")
    return {"ok": not issues, "issues": issues}

