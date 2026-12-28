"""A local, bounded, priority-aging dispatch queue.

Higher integer priorities run first. Each pending job gains one priority unit
per ``aging_interval`` of waiting; ties follow submission order. Time must be
finite and monotonic. Dispatch and completion are nonblocking, thread-safe
operations; callers must promptly dispatch when capacity is available and
complete every dispatched job, including failed evaluations.

For priorities in [Pmin, Pmax], interval A, pending limit Q, and service
(including the delay before a worker calls complete and dispatch again) at
most S, an accepted job starts within (Pmax - Pmin)*A + (Q + 1)*S, assuming
at least one worker remains available and calls dispatch promptly. Once the
job has waited the first term, later arrivals cannot overtake it; at most Q
pending jobs and the currently active work can precede it. This conservative
bound requires a finite initial queue and does not hold for stalled workers,
unbounded service or delayed polling. The queue does not run workers itself.

IDs must be unique for the scheduler's lifetime. Completed IDs are retained
in memory to reject reuse and make duplicate completions harmless, so lifetime
memory grows with the number of submissions even though pending work is bounded.
There is no persistence or cross-process coordination.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from fractions import Fraction
import math
import threading
import time
from typing import Any


@dataclass(frozen=True)
class Job:
    id: str
    payload: Any
    priority: int
    submitted_at: float
    sequence: int


@dataclass(frozen=True)
class PriorityStats:
    dispatched: int = 0
    completed: int = 0
    total_wait: float = 0.0
    max_wait: float = 0.0


class FairScheduler:
    """Nonblocking local queue; ``max_pending`` excludes active jobs."""

    def __init__(self, max_concurrency: int, max_pending: int, *,
                 min_priority: int, max_priority: int, aging_interval: float,
                 clock: Callable[[], float] = time.monotonic) -> None:
        for name, value in (("max_concurrency", max_concurrency),
                            ("max_pending", max_pending)):
            if isinstance(value, bool) or not isinstance(value, int) or value < 1:
                raise ValueError(f"{name} must be a positive integer")
        if any(isinstance(p, bool) or not isinstance(p, int)
               for p in (min_priority, max_priority)) or min_priority > max_priority:
            raise ValueError("priority bounds must be ordered integers")
        if (isinstance(aging_interval, bool) or not isinstance(aging_interval, (int, float))
                or not math.isfinite(aging_interval) or aging_interval <= 0):
            raise ValueError("aging_interval must be finite and positive")
        if not callable(clock):
            raise ValueError("clock must be callable")
        self._max_concurrency = max_concurrency
        self._max_pending = max_pending
        self._min_priority = min_priority
        self._max_priority = max_priority
        self._interval = aging_interval
        self._clock = clock
        self._last_time: float | None = None
        self._lock = threading.Lock()
        self._pending: dict[str, Job] = {}
        self._active: dict[str, Job] = {}
        self._seen: set[str] = set()
        self._stats: dict[int, PriorityStats] = {}
        self._sequence = 0

    def _now(self) -> float:
        now = self._clock()
        if (isinstance(now, bool) or not isinstance(now, (int, float))
                or not math.isfinite(now) or (self._last_time is not None and now < self._last_time)):
            raise ValueError("clock must return finite monotonic time")
        self._last_time = now
        return now

    def submit(self, id: str, payload: Any, priority: int) -> None:
        """Enqueue a unique ID or raise without changing queue state."""
        if not isinstance(id, str) or not id:
            raise ValueError("id must be a nonempty string")
        if (isinstance(priority, bool) or not isinstance(priority, int)
                or not self._min_priority <= priority <= self._max_priority):
            raise ValueError("priority is outside the configured integer bounds")
        with self._lock:
            if id in self._seen:
                raise ValueError("id already submitted")
            if len(self._pending) >= self._max_pending:
                raise OverflowError("pending queue is full")
            now = self._now()
            job = Job(id, payload, priority, now, self._sequence)
            self._pending[id] = job
            self._seen.add(id)
            self._sequence += 1

    def dispatch(self) -> Job | None:
        """Reserve capacity for the highest aged priority, if available."""
        with self._lock:
            if not self._pending or len(self._active) >= self._max_concurrency:
                return None
            now = self._now()
            # Removing the common now/interval term gives the same ordering.
            job = max(self._pending.values(), key=lambda j: (
                j.priority * Fraction(self._interval) - Fraction(j.submitted_at), -j.sequence))
            wait = now - job.submitted_at
            old = self._stats.get(job.priority, PriorityStats())
            self._stats[job.priority] = PriorityStats(
                old.dispatched + 1, old.completed, old.total_wait + wait,
                max(old.max_wait, wait))
            del self._pending[job.id]
            self._active[job.id] = job
            return job

    def complete(self, id: str) -> bool:
        """Release an active ID exactly once; return False for all others."""
        with self._lock:
            job = self._active.pop(id, None)
            if job is None:
                return False
            old = self._stats[job.priority]
            self._stats[job.priority] = PriorityStats(
                old.dispatched, old.completed + 1, old.total_wait, old.max_wait)
            return True

    @property
    def pending_ids(self) -> frozenset[str]:
        with self._lock:
            return frozenset(self._pending)

    @property
    def active_ids(self) -> frozenset[str]:
        with self._lock:
            return frozenset(self._active)

    def stats(self) -> dict[int, PriorityStats]:
        """Snapshot counts and observed queue wait at dispatch by priority."""
        with self._lock:
            return self._stats.copy()
