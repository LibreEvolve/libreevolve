"""Bounded cross-candidate pipelining of an explicit filter and heavy stage.

The heavy callable may run a StageScheduler for the candidate's remaining
stages. This standalone coordinator does not dispatch to the search loop or
reserve evaluator allowances. Callers must close an abandoned iterator; close
cancels queued work and joins running callables, which cannot be interrupted.
"""

from __future__ import annotations

import threading
import time
from collections.abc import Callable, Iterable, Iterator
from concurrent.futures import FIRST_COMPLETED, Future, ThreadPoolExecutor, wait
from dataclasses import dataclass
from heapq import heappop, heappush
from typing import Any, Generic, TypeVar

from libreevolve.core.async_evaluator import interval_overlap_summary
from libreevolve.core.stage_scheduler import StageVerdict

Candidate = TypeVar("Candidate")
Heavy = TypeVar("Heavy")
_TimedInterval = tuple[str, int, float, float]


def _count_cross_stage_overlaps(intervals: Iterable[_TimedInterval]) -> int:
    """Count positive fast/heavy intersections from different submissions."""
    active: list[tuple[float, str, int]] = []
    active_by_stage: dict[str, int] = {"fast": 0, "heavy": 0}
    active_by_submission: dict[tuple[str, int], int] = {}
    overlaps = 0

    for stage, sequence, start, end in sorted(intervals, key=lambda item: item[2]):
        if end <= start:
            continue
        while active and active[0][0] <= start:
            _, old_stage, old_sequence = heappop(active)
            active_by_stage[old_stage] -= 1
            key = (old_stage, old_sequence)
            active_by_submission[key] -= 1
            if active_by_submission[key] == 0:
                del active_by_submission[key]

        if stage == "fast":
            opposite = "heavy"
        elif stage == "heavy":
            opposite = "fast"
        else:
            continue
        overlaps += active_by_stage[opposite] - active_by_submission.get(
            (opposite, sequence), 0
        )
        heappush(active, (end, stage, sequence))
        active_by_stage[stage] += 1
        key = (stage, sequence)
        active_by_submission[key] = active_by_submission.get(key, 0) + 1
    return overlaps


@dataclass(frozen=True)
class PipelineOutcome(Generic[Candidate, Heavy]):
    """One result, released in the same order as its candidate was submitted."""

    sequence: int
    candidate: Candidate
    fast: StageVerdict
    heavy: Heavy | None


class StagePipelineCoordinator(Generic[Candidate, Heavy]):
    """Run independent candidates through separate filter and heavy pools.

    ``capacity`` bounds all submitted but not yet released candidates, including
    completed results waiting behind earlier work. The fast callable must return
    a StageVerdict; a failed verdict is released without invoking heavy. The
    heavy callable receives the candidate and its passing fast verdict. Iteration
    propagates callable and input errors after cancelling queued work and joining
    both pools. One evaluation may run at a time per coordinator.
    """

    def __init__(
        self,
        fast: Callable[[Candidate], StageVerdict],
        heavy: Callable[[Candidate, StageVerdict], Heavy],
        *,
        fast_workers: int,
        heavy_workers: int,
        capacity: int,
    ) -> None:
        for name, value in (
            ("fast_workers", fast_workers),
            ("heavy_workers", heavy_workers),
            ("capacity", capacity),
        ):
            if isinstance(value, bool) or not isinstance(value, int):
                raise TypeError(f"{name} must be an integer")
            if value < 1:
                raise ValueError(f"{name} must be positive")
        if not callable(fast) or not callable(heavy):
            raise TypeError("fast and heavy must be callable")
        self._fast = fast
        self._heavy = heavy
        self._fast_workers = fast_workers
        self._heavy_workers = heavy_workers
        self._capacity = capacity
        self._active = threading.Lock()
        self._interval_lock = threading.Lock()
        self._intervals: list[_TimedInterval] = []

    def interval_overlap_summary(self) -> dict[str, Any]:
        """Summarize completed fast and heavy callable intervals in this run."""
        with self._interval_lock:
            intervals = tuple((start, end) for _, _, start, end in self._intervals)
        return interval_overlap_summary(intervals)

    def _cross_stage_overlap_count(self) -> int:
        """Count overlapping fast/heavy intervals from different submissions."""
        with self._interval_lock:
            intervals = tuple(self._intervals)
        return _count_cross_stage_overlaps(intervals)

    def _timed(
        self, stage: str, sequence: int, function: Callable[..., Any], *args: Any
    ) -> Any:
        start = time.perf_counter()
        try:
            return function(*args)
        finally:
            end = time.perf_counter()
            with self._interval_lock:
                self._intervals.append((stage, sequence, start, end))

    def evaluate(
        self, candidates: Iterable[Candidate]
    ) -> Iterator[PipelineOutcome[Candidate, Heavy]]:
        """Yield outcomes in submission order; close the iterator if abandoned."""
        if not self._active.acquire(blocking=False):
            raise RuntimeError("coordinator already has an active evaluation")
        fast_pool = heavy_pool = None
        try:
            with self._interval_lock:
                self._intervals.clear()
            fast_pool = ThreadPoolExecutor(
                max_workers=self._fast_workers, thread_name_prefix="stage-fast"
            )
            heavy_pool = ThreadPoolExecutor(
                max_workers=self._heavy_workers, thread_name_prefix="stage-heavy"
            )
            source = iter(candidates)
            pending: dict[Future[Any], tuple[int, Candidate, StageVerdict | None]] = {}
            ready: dict[int, PipelineOutcome[Candidate, Heavy]] = {}
            submitted = released = 0
            exhausted = False
            while True:
                while not exhausted and submitted - released < self._capacity:
                    try:
                        candidate = next(source)
                    except StopIteration:
                        exhausted = True
                        break
                    future = fast_pool.submit(
                        self._timed, "fast", submitted, self._fast, candidate
                    )
                    pending[future] = (submitted, candidate, None)
                    submitted += 1
                if released in ready:
                    outcome = ready.pop(released)
                    released += 1
                    yield outcome
                    continue
                if not pending:
                    break
                done, _ = wait(pending, return_when=FIRST_COMPLETED)
                for future in sorted(done, key=lambda item: pending[item][0]):
                    sequence, candidate, verdict = pending.pop(future)
                    result = future.result()
                    if verdict is None:
                        if not isinstance(result, StageVerdict):
                            raise TypeError("fast callable must return a StageVerdict")
                        if result.passed:
                            heavy_future = heavy_pool.submit(
                                self._timed,
                                "heavy",
                                sequence,
                                self._heavy,
                                candidate,
                                result,
                            )
                            pending[heavy_future] = (sequence, candidate, result)
                        else:
                            ready[sequence] = PipelineOutcome(
                                sequence, candidate, result, None
                            )
                    else:
                        ready[sequence] = PipelineOutcome(sequence, candidate, verdict, result)
        finally:
            # Cancel both queues before joining either pool, even on GeneratorExit.
            if fast_pool is not None:
                fast_pool.shutdown(wait=False, cancel_futures=True)
            if heavy_pool is not None:
                heavy_pool.shutdown(wait=False, cancel_futures=True)
            try:
                if fast_pool is not None:
                    fast_pool.shutdown(wait=True, cancel_futures=True)
                if heavy_pool is not None:
                    heavy_pool.shutdown(wait=True, cancel_futures=True)
            finally:
                self._active.release()
