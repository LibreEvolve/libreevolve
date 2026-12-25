"""Cross-generation lookahead pipelining for :func:`libreevolve.core.loop.evolve`.

With ``Config.async_generation_window`` (``W``) greater than one and
``Config.async_candidate_evaluation`` enabled, the run loop
keeps sampling (parent selection, prompt building, the mutation LLM call and
mutation apply) on the calling thread while candidate evaluations run on a
:class:`~libreevolve.core.async_coordinator.BoundedEvaluationCoordinator`
worker. Sampling of generation ``g + 1 .. g + W - 1`` can therefore overlap the
evaluation of generation ``g``.

By default the worker evaluations are dispatched through
:class:`~libreevolve.core.async_evaluator.AsyncCandidateEvaluationController`
(``ControllerEvaluationDispatcher``), which wraps that same coordinator and
adds in-order release validation, interval-overlap telemetry and an
exactly-once dispatch ledger; ``dispatch=DISPATCH_DIRECT_COORDINATOR`` keeps
the direct coordinator. Results and admission order are the same either way.

Determinism comes from fixed drain points, never from completion timing:

* before the first proposal of loop generation ``g`` is sampled, every
  candidate of generations ``<= g - W`` is admitted, in global submission
  order, on the calling thread (:meth:`CrossGenerationLookahead.drain_through`);
* every remaining candidate is admitted, in order, when the loop ends
  (:meth:`CrossGenerationLookahead.drain_all`).

Admission, migration (which runs when a generation's last proposal is
admitted), prompt and backend rewards and every RNG draw therefore happen on
the calling thread at points that depend only on the run's configuration and
outcomes. Evaluation completion order cannot change what is admitted or when.

Boundaries, stated plainly:

* One local evaluation worker thread in one process, whatever
  ``async_evaluator_workers`` declares. Evaluations are serialized among
  themselves; the overlap is between sampling (still on the calling thread,
  so ``async_llm_sampling`` alone does not enable lookahead) and evaluation.
  This is not a distributed evaluator and not a security sandbox.
* Detailed evaluator budgets (evaluator seconds, subprocess attempts, stage
  samples, retries, timeouts and budget exhaustions) cannot be reserved before
  an evaluation runs, so with any of them configured the loop keeps the
  generation barrier (window ``1``) and records why
  (:func:`lookahead_barrier_reason`). ``max_evaluations`` is reserved exactly:
  pending evaluator submissions count against it and the pipeline drains
  before the limit could be overshot.
* A timed-out or cancelled running evaluation keeps its worker thread until
  the evaluator returns; ``CascadeEvaluator`` enforces subprocess timeouts.
"""

from __future__ import annotations

from collections import deque
from collections.abc import Callable, Iterator, Mapping
from dataclasses import dataclass
import threading
import time
from typing import Any

from libreevolve.core.async_evaluation_dispatch import (
    DISPATCH_ASYNC_CONTROLLER,
    DISPATCH_DIRECT_COORDINATOR,
    DISPATCH_MODES,
    ControllerEvaluationDispatcher,
)
from libreevolve.core.async_coordinator import (
    MAX_ASYNC_EVALUATION_QUEUE_CAPACITY,
    STATUS_EVALUATED,
    BoundedEvaluationCoordinator,
    CompletedEvaluation,
    EvaluationJob,
)
from libreevolve.core.candidate import CandidateWorkspace
from libreevolve.core.config import MAX_ASYNC_GENERATION_WINDOW
from libreevolve.core.evaluator import EvaluationResult


CROSS_GENERATION_LOOKAHEAD_SCHEMA = "libreevolve.cross_generation_lookahead.v1"
LOOKAHEAD_CONTROLLER_MODEL = "single_process_cross_generation_lookahead"
LOOKAHEAD_DRAIN_POLICY = "admit_generation_g_before_sampling_generation_g_plus_window"
LOOKAHEAD_EVALUATION_WORKERS = 1
MAX_LOOKAHEAD_INTERVAL_RECORDS = 10_000

BARRIER_REASON_DETAILED_EVALUATOR_BUDGET = (
    "detailed_evaluator_budget_requires_exact_pre_reservation"
)
BARRIER_REASON_ASYNC_EVALUATION_DISABLED = "async_candidate_evaluation_disabled"

DETAILED_EVALUATOR_BUDGET_FIELDS = (
    "max_evaluator_seconds",
    "max_evaluator_subprocess_attempts",
    "max_evaluator_stage_samples",
    "max_evaluator_retry_attempts",
    "max_evaluator_timeouts",
    "max_evaluator_sample_budget_exhaustions",
    "max_evaluator_stage_budget_exhaustions",
)

LOOKAHEAD_LIMITATIONS = (
    "single_local_evaluation_worker_thread",
    "sampling_runs_on_the_calling_thread",
    "not_distributed",
    "not_a_security_sandbox",
    "overlap_timing_is_measured_not_replayed",
)

EvaluateFn = Callable[[CandidateWorkspace, object | None], EvaluationResult]

__all__ = [
    "BARRIER_REASON_ASYNC_EVALUATION_DISABLED",
    "BARRIER_REASON_DETAILED_EVALUATOR_BUDGET",
    "CROSS_GENERATION_LOOKAHEAD_SCHEMA",
    "DETAILED_EVALUATOR_BUDGET_FIELDS",
    "LOOKAHEAD_CONTROLLER_MODEL",
    "MAX_ASYNC_GENERATION_WINDOW",
    "CrossGenerationLookahead",
    "LookaheadDrainItem",
    "barrier_fallback_telemetry",
    "effective_generation_window",
    "lookahead_barrier_reason",
    "lookahead_capacity",
]


def lookahead_barrier_reason(config: Any) -> str | None:
    """Why a configured window above one still runs with a generation barrier.

    Returns ``None`` when lookahead can run (or when the window is one, which
    is the barrier by definition and needs no reason).
    """

    if int(config.async_generation_window) <= 1:
        return None
    if not getattr(config, "async_candidate_evaluation", False):
        return BARRIER_REASON_ASYNC_EVALUATION_DISABLED
    if detailed_evaluator_budget_fields(config):
        return BARRIER_REASON_DETAILED_EVALUATOR_BUDGET
    return None


def detailed_evaluator_budget_fields(config: Any) -> list[str]:
    """Configured evaluator budgets that need exact pre-reservation."""

    return [
        name
        for name in DETAILED_EVALUATOR_BUDGET_FIELDS
        if getattr(config, name, None) is not None
    ]


def effective_generation_window(config: Any) -> int:
    """The window the loop actually runs with (``1`` means the serial barrier)."""

    window = int(config.async_generation_window)
    if window <= 1 or lookahead_barrier_reason(config) is not None:
        return 1
    return window


def lookahead_capacity(window: int, proposals_per_generation: int) -> int:
    """Most candidates that can be pending admission at once."""

    return int(window) * int(proposals_per_generation)


def barrier_fallback_telemetry(config: Any) -> dict[str, Any]:
    """Manifest record for a configured window that fell back to the barrier."""

    return {
        "schema": CROSS_GENERATION_LOOKAHEAD_SCHEMA,
        "status": "generation_barrier_fallback",
        "controller_model": "single_process_serial_loop",
        "configured_window": int(config.async_generation_window),
        "effective_window": 1,
        "barrier_reason": lookahead_barrier_reason(config),
        "barrier_budget_fields": detailed_evaluator_budget_fields(config),
        "async_candidate_evaluation": bool(getattr(config, "async_candidate_evaluation", False)),
        "async_llm_sampling": bool(getattr(config, "async_llm_sampling", False)),
        "evaluation_workers": 0,
        "observed_overlap": False,
    }


@dataclass(frozen=True)
class LookaheadDrainItem:
    """One candidate released for admission, in global submission order."""

    order: int
    generation: int
    payload: Any
    result: EvaluationResult | None
    evaluated_by_worker: bool


@dataclass
class _Entry:
    order: int
    generation: int
    payload: Any
    resolved: EvaluationResult | None
    workspace: CandidateWorkspace | None
    candidate_id: str | None


@dataclass(frozen=True)
class _SpanTag:
    """Carries the candidate id to the worker next to the real diff error.

    The async controller hands the evaluator a private copy of the workspace,
    so spans are keyed by candidate id, never by workspace identity.
    """

    candidate_id: str
    diff_error: object | None


@dataclass
class _EvaluationSpan:
    order: int
    generation: int
    candidate_id: str
    started: float | None = None
    finished: float | None = None


class CrossGenerationLookahead:
    """Pending-candidate pipeline with deterministic, generation-grouped drains."""

    def __init__(
        self,
        evaluate: EvaluateFn,
        *,
        window: int,
        proposals_per_generation: int,
        clock: Callable[[], float] = time.monotonic,
        dispatch: str = DISPATCH_ASYNC_CONTROLLER,
        timeout_sec: float | None = None,
        restore_state: Mapping[str, Any] | None = None,
    ) -> None:
        if not callable(evaluate):
            raise ValueError("evaluate must be callable")
        if not callable(clock):
            raise ValueError("clock must be callable")
        if dispatch not in DISPATCH_MODES:
            raise ValueError(f"dispatch must be one of {DISPATCH_MODES}")
        if restore_state is not None and dispatch != DISPATCH_ASYNC_CONTROLLER:
            raise ValueError("restore_state needs the async controller dispatch")
        if (
            isinstance(window, bool)
            or not isinstance(window, int)
            or not 2 <= window <= MAX_ASYNC_GENERATION_WINDOW
        ):
            raise ValueError(
                "lookahead window must be an integer between 2 and "
                f"{MAX_ASYNC_GENERATION_WINDOW}"
            )
        if (
            isinstance(proposals_per_generation, bool)
            or not isinstance(proposals_per_generation, int)
            or proposals_per_generation < 1
        ):
            raise ValueError("proposals_per_generation must be a positive integer")
        capacity = lookahead_capacity(window, proposals_per_generation)
        if capacity > MAX_ASYNC_EVALUATION_QUEUE_CAPACITY:
            raise ValueError(
                "async_generation_window * proposals_per_generation must be at most "
                f"{MAX_ASYNC_EVALUATION_QUEUE_CAPACITY}"
            )
        self._evaluate = evaluate
        self._window = window
        self._proposals_per_generation = proposals_per_generation
        self._capacity = capacity
        self._clock = clock
        self._lock = threading.Lock()
        self._dispatch = dispatch
        self._dispatcher: ControllerEvaluationDispatcher | None = None
        self._coordinator: Any
        if dispatch == DISPATCH_ASYNC_CONTROLLER:
            self._dispatcher = ControllerEvaluationDispatcher(
                self._timed_evaluate,
                worker_count=LOOKAHEAD_EVALUATION_WORKERS,
                queue_capacity=capacity,
                max_backlog=capacity,
                timeout_sec=timeout_sec,
                restore_state=restore_state,
            )
            self._coordinator = self._dispatcher
        else:
            self._coordinator = BoundedEvaluationCoordinator(
                self._timed_evaluate,
                worker_count=LOOKAHEAD_EVALUATION_WORKERS,
                queue_capacity=capacity,
                max_backlog=capacity,
                timeout_sec=timeout_sec,
            )
        self._pending: deque[_Entry] = deque()
        self._released: dict[str, CompletedEvaluation] = {}
        self._worker_errors: dict[str, Exception] = {}
        self._spans_by_candidate: dict[str, _EvaluationSpan] = {}
        self._evaluation_spans: list[_EvaluationSpan] = []
        self._sampling: dict[int, list[float]] = {}
        self._last_order: int | None = None
        self._submitted = 0
        self._worker_submissions = 0
        self._resolved_without_worker = 0
        self._admitted = 0
        self._lookahead_proposals = 0
        self._max_pending = 0
        self._max_generations_in_flight = 0
        self._abandoned = 0
        self._closed = False

    # ------------------------------------------------------------------ sampling

    @property
    def window(self) -> int:
        return self._window

    @property
    def pending_count(self) -> int:
        return len(self._pending)

    def pending_evaluator_reservations(self) -> int:
        """Pending candidates that will consume an evaluator call when admitted."""

        return sum(1 for entry in self._pending if entry.resolved is None)

    def mark_sampling(self, generation: int) -> None:
        """Note that the calling thread is sampling a proposal of ``generation``."""

        now = self._clock()
        interval = self._sampling.setdefault(generation, [now, now])
        interval[1] = max(interval[1], now)
        earlier = {entry.generation for entry in self._pending if entry.generation < generation}
        if earlier:
            self._lookahead_proposals += 1
        in_flight = len(earlier | {generation})
        self._max_generations_in_flight = max(self._max_generations_in_flight, in_flight)

    def submit(
        self,
        *,
        order: int,
        generation: int,
        payload: Any,
        resolved: EvaluationResult | None = None,
        workspace: CandidateWorkspace | None = None,
        diff_error: object | None = None,
        candidate_id: str | None = None,
    ) -> None:
        """Queue one sampled candidate for ordered admission.

        ``resolved`` carries a result that needs no evaluator call (a cache
        hit or a static rejection); otherwise ``workspace`` is evaluated on the
        worker under ``candidate_id``.
        """

        if self._closed:
            raise RuntimeError("lookahead pipeline is closed")
        if self._last_order is not None and order <= self._last_order:
            raise ValueError("lookahead submissions must use increasing order")
        if len(self._pending) >= self._capacity:
            raise RuntimeError("lookahead pipeline capacity exceeded")
        entry = _Entry(
            order=order,
            generation=generation,
            payload=payload,
            resolved=resolved,
            workspace=None,
            candidate_id=None,
        )
        if resolved is None:
            if not isinstance(workspace, CandidateWorkspace) or not candidate_id:
                raise ValueError("an unresolved submission needs a workspace and candidate_id")
            span = _EvaluationSpan(
                order=order, generation=generation, candidate_id=candidate_id
            )
            if candidate_id in self._spans_by_candidate:
                raise ValueError(f"candidate {candidate_id!r} is already pending")
            # Register the span before dispatch: the worker may start at once.
            with self._lock:
                self._spans_by_candidate[candidate_id] = span
            try:
                self._coordinator.submit(
                    EvaluationJob(
                        candidate_id=candidate_id,
                        workspace=workspace,
                        diff_error=_SpanTag(candidate_id, diff_error),
                    ),
                    block=False,
                )
            except BaseException:
                with self._lock:
                    self._spans_by_candidate.pop(candidate_id, None)
                raise
            with self._lock:
                if len(self._evaluation_spans) < MAX_LOOKAHEAD_INTERVAL_RECORDS:
                    self._evaluation_spans.append(span)
            entry.workspace = workspace
            entry.candidate_id = candidate_id
            self._worker_submissions += 1
        else:
            self._resolved_without_worker += 1
        self._pending.append(entry)
        self._submitted += 1
        self._last_order = order
        self._max_pending = max(self._max_pending, len(self._pending))
        now = self._clock()
        interval = self._sampling.setdefault(generation, [now, now])
        interval[1] = max(interval[1], now)

    # ------------------------------------------------------------------- drains

    def drain_through(self, generation: int) -> Iterator[LookaheadDrainItem]:
        """Release, in order, every pending candidate of generations ``<= generation``."""

        while self._pending and self._pending[0].generation <= generation:
            yield self._release_head()

    def drain_for_sampling(self, generation: int) -> Iterator[LookaheadDrainItem]:
        """Drain point before sampling generation ``generation``."""

        return self.drain_through(generation - self._window)

    def drain_all(self) -> Iterator[LookaheadDrainItem]:
        """Release every pending candidate in order."""

        while self._pending:
            yield self._release_head()

    def _release_head(self) -> LookaheadDrainItem:
        entry = self._pending[0]
        if entry.resolved is not None:
            self._pending.popleft()
            self._admitted += 1
            return LookaheadDrainItem(
                order=entry.order,
                generation=entry.generation,
                payload=entry.payload,
                result=entry.resolved,
                evaluated_by_worker=False,
            )
        assert entry.candidate_id is not None
        while entry.candidate_id not in self._released:
            for completed in self._coordinator.collect(wait=True):
                self._released[completed.candidate_id] = completed
        completed = self._released.pop(entry.candidate_id)
        self._pending.popleft()
        with self._lock:
            self._spans_by_candidate.pop(entry.candidate_id, None)
            error = self._worker_errors.pop(entry.candidate_id, None)
        if completed.status != STATUS_EVALUATED:
            if error is not None:
                raise error
            raise RuntimeError(
                f"lookahead evaluation of {entry.candidate_id!r} ended with "
                f"status {completed.status!r}"
            )
        self._admitted += 1
        return LookaheadDrainItem(
            order=entry.order,
            generation=entry.generation,
            payload=entry.payload,
            result=completed.result,
            evaluated_by_worker=True,
        )

    def _timed_evaluate(
        self, workspace: CandidateWorkspace, tagged: object | None
    ) -> EvaluationResult:
        if not isinstance(tagged, _SpanTag):
            raise RuntimeError("lookahead job is missing its candidate tag")
        with self._lock:
            span = self._spans_by_candidate.get(tagged.candidate_id)
        if span is not None:
            span.started = self._clock()
        try:
            return self._evaluate(workspace, tagged.diff_error)
        except Exception as exc:
            if span is not None:
                with self._lock:
                    self._worker_errors[span.candidate_id] = exc
            raise
        finally:
            if span is not None:
                span.finished = self._clock()

    # ---------------------------------------------------------------- lifecycle

    def close(self, *, cancel_pending: bool = False, join_timeout: float | None = 10.0) -> None:
        """Stop the worker. Pending candidates left unadmitted are counted as abandoned."""

        if self._closed:
            return
        self._closed = True
        self._abandoned = len(self._pending)
        self._coordinator.close(cancel_pending=cancel_pending, join_timeout=join_timeout)

    def telemetry(self) -> dict[str, Any]:
        """Manifest controller telemetry, including observed overlap."""

        overlap = self._observed_overlap()
        return {
            "schema": CROSS_GENERATION_LOOKAHEAD_SCHEMA,
            "status": "lookahead_pipeline",
            "controller_model": LOOKAHEAD_CONTROLLER_MODEL,
            "configured_window": self._window,
            "effective_window": self._window,
            "barrier_reason": None,
            "evaluation_workers": LOOKAHEAD_EVALUATION_WORKERS,
            "drain_policy": LOOKAHEAD_DRAIN_POLICY,
            "admission_order": "global_submission_order",
            "capacity": self._capacity,
            "submitted_candidates": self._submitted,
            "worker_evaluations": self._worker_submissions,
            "resolved_without_worker": self._resolved_without_worker,
            "admitted_candidates": self._admitted,
            "abandoned_pending_candidates": self._abandoned,
            "lookahead_proposals": self._lookahead_proposals,
            "max_pending_candidates": self._max_pending,
            "max_generations_in_flight": self._max_generations_in_flight,
            "observed_overlap": overlap["overlapping_pairs"] > 0,
            "cross_generation_overlap": overlap,
            "limitations": list(LOOKAHEAD_LIMITATIONS),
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
        """A resumable dispatch record; refused while candidates are pending."""
        if self._dispatcher is None:
            raise RuntimeError("dispatch state needs the async controller dispatch")
        if self._pending:
            raise RuntimeError("dispatch state can only be saved once the pipeline is drained")
        return self._dispatcher.dispatch_state()

    def _observed_overlap(self) -> dict[str, Any]:
        with self._lock:
            spans = [
                (span.generation, span.started, span.finished)
                for span in self._evaluation_spans
                if span.started is not None and span.finished is not None
            ]
        sampling = {
            generation: (interval[0], interval[1])
            for generation, interval in self._sampling.items()
        }
        total = 0.0
        pairs = 0
        generations: set[int] = set()
        for generation, started, finished in spans:
            for later, (sample_start, sample_end) in sampling.items():
                if later <= generation:
                    continue
                overlap = min(finished, sample_end) - max(started, sample_start)
                if overlap > 0.0:
                    total += overlap
                    pairs += 1
                    generations.add(generation)
        return {
            "measure": "evaluation_interval_of_generation_g_vs_sampling_interval_of_later_generations",
            "clock": "monotonic",
            "evaluation_intervals": len(spans),
            "sampling_intervals": len(sampling),
            "overlapping_pairs": pairs,
            "overlap_seconds": round(total, 6),
            "generations_with_overlap": sorted(generations),
        }


@dataclass
class BegunCandidateEvaluation:
    """Main-thread state between the pre-evaluation checks and the evaluator call.

    ``result`` is set when no evaluator call is needed (a cache hit or a static
    consistency rejection); otherwise the evaluator result is completed later
    with the stored duplicate-work fingerprint, observation and consistency
    report.
    """

    result: EvaluationResult | None = None
    fingerprint: object | None = None
    observation: dict | None = None
    consistency_report: object | None = None


@dataclass(frozen=True)
class CandidateAdmissionCapture:
    """Sampling-time values a deferred admission must not read live.

    ``llm_call_end`` is ``None`` for an immediate (serial) admission, which reads
    the live LLM call span exactly as before; a deferred admission bounds the
    span to the calls made while sampling this candidate.
    """

    prompt: str
    prompt_metadata: dict
    context_text: object
    llm_call_start: int | None
    llm_call_end: int | None
    prompt_guard_record: dict | None
    novelty_verdict: object | None = None
