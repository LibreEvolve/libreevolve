"""In-process capability routing and slot accounting, independent of execution.

Requests are served oldest first among those that can use a free slot; ties
follow submission order. A worker with fewer extra capabilities and tags is
preferred, then its ID. There is no hardware discovery or worker execution.
Callers must acknowledge cancellation of running work only after it has stopped;
releasing its slot sooner would allow actual work to exceed the slot limit.
"""

from __future__ import annotations

import math
import threading
import time
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from enum import Enum
from typing import Literal


class Capability(str, Enum):
    CPU_ONLY = "cpu_only"
    SIMD_AVX = "simd_avx"
    GPU_CUDA = "gpu_cuda"
    VERILOG_SIM = "verilog_sim"
    OCI_ROOTLESS = "oci_rootless"


def _name(value: str) -> None:
    if not isinstance(value, str) or not value.strip():
        raise ValueError("IDs and tags must be nonempty strings")


def _capabilities(values: Iterable[Capability]) -> frozenset[Capability]:
    result = frozenset(values)
    if any(not isinstance(value, Capability) for value in result):
        raise TypeError("capabilities must be Capability values")
    return result


def _tags(values: Iterable[str]) -> frozenset[str]:
    if isinstance(values, (str, bytes)):
        raise TypeError("tags must be a collection of strings")
    result = frozenset(values)
    for tag in result:
        _name(tag)
    return result


@dataclass(frozen=True)
class Worker:
    id: str
    capabilities: frozenset[Capability]
    tags: frozenset[str] = frozenset()
    slots: int = 1

    def __post_init__(self) -> None:
        _name(self.id)
        object.__setattr__(self, "capabilities", _capabilities(self.capabilities))
        object.__setattr__(self, "tags", _tags(self.tags))
        if isinstance(self.slots, bool) or not isinstance(self.slots, int):
            raise TypeError("slots must be an integer")
        if self.slots < 1:
            raise ValueError("slots must be positive")


@dataclass(frozen=True)
class WorkRequest:
    id: str
    capabilities: frozenset[Capability]
    tags: frozenset[str] = frozenset()

    def __post_init__(self) -> None:
        _name(self.id)
        object.__setattr__(self, "capabilities", _capabilities(self.capabilities))
        object.__setattr__(self, "tags", _tags(self.tags))


class NoCompatibleWorker(ValueError):
    """No registered worker has all requested capabilities and tags."""


State = Literal["queued", "running", "completed", "cancelled"]


@dataclass(frozen=True)
class WorkStatus:
    id: str
    state: State
    worker_id: str | None
    dispatch_latency_sec: float | None


@dataclass
class _Entry:
    request: WorkRequest
    queued_at: float
    state: State = "queued"
    worker_id: str | None = None
    dispatch_latency_sec: float | None = None

    def snapshot(self) -> WorkStatus:
        return WorkStatus(self.request.id, self.state, self.worker_id, self.dispatch_latency_sec)


class HardwareTierRouter:
    """A thread-safe, fixed fleet router with FIFO aging and bounded slots.

    IDs are unique for the lifetime of the router, including finished work.
    ``complete`` and ``cancel`` return False for already terminal work. A
    queued request can be cancelled immediately; a running request can only be
    cancelled after the caller has stopped it. The injected clock must return
    finite, nondecreasing monotonic seconds and must not call back into the router.
    """

    def __init__(self, workers: Iterable[Worker], *, clock: Callable[[], float] = time.monotonic):
        fleet = tuple(workers)
        if any(not isinstance(worker, Worker) for worker in fleet):
            raise TypeError("workers must be Worker instances")
        self._workers = {worker.id: worker for worker in fleet}
        if len(self._workers) != len(fleet):
            raise ValueError("worker IDs must be unique")
        self._occupied = {worker.id: 0 for worker in fleet}
        self._entries: dict[str, _Entry] = {}
        self._clock = clock
        self._last_time: float | None = None
        self._lock = threading.Lock()

    def _now(self) -> float:
        now = self._clock()
        if isinstance(now, bool) or not isinstance(now, (int, float)) or not math.isfinite(now):
            raise ValueError("clock must return finite monotonic seconds")
        if self._last_time is not None and now < self._last_time:
            raise ValueError("clock moved backwards")
        self._last_time = now
        return float(now)

    @staticmethod
    def _matches(worker: Worker, request: WorkRequest) -> bool:
        return request.capabilities <= worker.capabilities and request.tags <= worker.tags

    def submit(self, request: WorkRequest) -> WorkStatus:
        if not isinstance(request, WorkRequest):
            raise TypeError("request must be a WorkRequest")
        with self._lock:
            if request.id in self._entries:
                raise ValueError("work ID already exists")
            if not any(self._matches(worker, request) for worker in self._workers.values()):
                raise NoCompatibleWorker(request.id)
            now = self._now()
            entry = _Entry(request, now)
            self._entries[request.id] = entry
            self._dispatch(now)
            return entry.snapshot()

    def _dispatch(self, now: float) -> None:
        for entry in self._entries.values():
            if entry.state != "queued":
                continue
            candidates = [worker for worker in self._workers.values()
                          if self._occupied[worker.id] < worker.slots
                          and self._matches(worker, entry.request)]
            if not candidates:
                continue
            worker = min(candidates, key=lambda item: (
                len(item.capabilities - entry.request.capabilities) + len(item.tags - entry.request.tags),
                item.id,
            ))
            self._occupied[worker.id] += 1
            entry.state = "running"
            entry.worker_id = worker.id
            entry.dispatch_latency_sec = now - entry.queued_at

    def _finish(self, work_id: str, state: Literal["completed", "cancelled"]) -> bool:
        with self._lock:
            entry = self._entries[work_id]
            if entry.state in ("completed", "cancelled"):
                return False
            if state == "completed" and entry.state != "running":
                raise ValueError("queued work cannot complete")
            now = self._now()
            if entry.state == "running":
                assert entry.worker_id is not None
                self._occupied[entry.worker_id] -= 1
            entry.state = state
            self._dispatch(now)
            return True

    def complete(self, work_id: str) -> bool:
        return self._finish(work_id, "completed")

    def cancel(self, work_id: str) -> bool:
        return self._finish(work_id, "cancelled")

    def status(self, work_id: str) -> WorkStatus:
        with self._lock:
            return self._entries[work_id].snapshot()

    def report(self) -> dict:
        """Return a detached, JSON-serializable routing snapshot."""
        with self._lock:
            return {
                "schema": "libreevolve.hardware_tier_routing.v1",
                "workers": [
                    {"id": worker.id, "capabilities": sorted(c.value for c in worker.capabilities),
                     "tags": sorted(worker.tags), "slots": worker.slots,
                     "occupied": self._occupied[worker.id]}
                    for worker in sorted(self._workers.values(), key=lambda item: item.id)
                ],
                "work": [
                    {"id": e.request.id, "capabilities": sorted(c.value for c in e.request.capabilities),
                     "tags": sorted(e.request.tags), "state": e.state,
                     "worker_id": e.worker_id, "dispatch_latency_sec": e.dispatch_latency_sec}
                    for e in self._entries.values()
                ],
            }
