"""Deterministic, offline throughput simulations; these are not machine benchmarks.

Times are integer nanoseconds. Each worker performs serialization, lease handling,
then evaluation sequentially; workers overlap independently. Overhead totals are
worker time, not additive components of elapsed makespan. A configured failure
consumes a full evaluation attempt and revokes its lease; the manager requeues it.
The same dispatch allowance applies to every mode, including retries.
"""

from collections import deque
from dataclasses import dataclass, replace
import heapq

from libreevolve.core.worker_pool import WorkerLeaseManager


@dataclass(frozen=True)
class Task:
    candidate_id: str
    duration: int


@dataclass(frozen=True)
class Result:
    simulation: bool
    completed_ids: tuple[str, ...]
    attempts: int
    useful_time: int
    wasted_time: int
    serialization_time: int
    lease_time: int
    makespan: int
    throughput: float | None = None
    speedup: float | None = None


def compare(
    tasks: tuple[Task, ...], *, workers: int, max_attempts: int,
    serialization: int = 0, lease_handling: int = 0,
    retry_ids: frozenset[str] = frozenset(),
) -> dict[str, Result]:
    """Simulate the same immutable workload in serial, async and leased modes.

    ``max_attempts`` is the total number of dispatched evaluations per mode.
    ``retry_ids`` names leased candidates whose first attempt fails after its
    full service time. It does not introduce failures into the other modes.
    Throughput (results per nanosecond) and serial speedup are reported only
    when every mode completed the same nonempty set of candidate identities.
    """
    if not isinstance(tasks, tuple) or not tasks or any(not isinstance(t, Task) for t in tasks):
        raise ValueError("tasks must be a nonempty tuple of Task")
    if any(not isinstance(t.candidate_id, str) or not t.candidate_id.strip()
           or type(t.duration) is not int or t.duration <= 0 for t in tasks):
        raise ValueError("tasks need nonempty identities and positive integer durations")
    ids = tuple(t.candidate_id for t in tasks)
    if len(set(ids)) != len(ids):
        raise ValueError("candidate identities must be unique")
    if any(type(v) is not int or v <= 0 for v in (workers, max_attempts)):
        raise ValueError("workers and max_attempts must be positive integers")
    if any(type(v) is not int or v < 0 for v in (serialization, lease_handling)):
        raise ValueError("overheads must be nonnegative integers")
    if not isinstance(retry_ids, frozenset) or not retry_ids <= set(ids):
        raise ValueError("retry_ids must be a frozenset of candidate identities")

    results = {
        "serial": _simulate(tasks, 1, max_attempts, 0, 0, frozenset(), False),
        "local_async": _simulate(tasks, workers, max_attempts, 0, 0, frozenset(), False),
        "leased": _simulate(tasks, workers, max_attempts, serialization, lease_handling,
                            retry_ids, True),
    }
    completed = results["serial"].completed_ids
    if completed and all(r.completed_ids == completed for r in results.values()):
        serial_time = results["serial"].makespan
        results = {name: replace(r, throughput=len(completed) / r.makespan,
                                 speedup=serial_time / r.makespan)
                   for name, r in results.items()}
    return results


def _simulate(
    tasks: tuple[Task, ...], workers: int, budget: int, serialization: int,
    lease_handling: int, retry_ids: frozenset[str], leased: bool,
) -> Result:
    clock = [0]
    manager = None
    queue = deque(tasks)
    if leased:
        # Every simulated attempt finishes well before this TTL; failure is a
        # worker revocation, not an expiry. The clock is still shared with the manager.
        ttl = max(1, (sum(t.duration for t in tasks) + serialization + lease_handling) *
                  (budget + 1))
        manager = WorkerLeaseManager(ttl_seconds=ttl, max_attempts_per_item=2,
                                     max_dispatches=budget, clock=lambda: clock[0])
        for index, task in enumerate(tasks):
            manager.add(f"work-{index}", task)
    events = []
    free = list(range(min(workers, budget, len(tasks))))
    heapq.heapify(free)
    attempts = useful = wasted = serial_total = lease_total = 0
    completed = set()
    now = 0
    while free or events:
        while free and attempts < budget:
            worker = heapq.heappop(free)
            grant = manager.claim(f"worker-{worker}") if manager else None
            if manager:
                if grant is None:
                    heapq.heappush(free, worker)
                    break
                task = grant.payload
            else:
                if not queue:
                    heapq.heappush(free, worker)
                    break
                task = queue.popleft()
            attempts += 1
            serial_total += serialization
            lease_total += lease_handling
            failed = bool(manager and task.candidate_id in retry_ids and grant.attempt == 1)
            finish = now + serialization + lease_handling + task.duration
            heapq.heappush(events, (finish, worker, task, grant, failed))
        if not events:
            break
        now, worker, task, grant, failed = heapq.heappop(events)
        clock[0] = now
        if failed:
            wasted += task.duration
            assert manager is not None
            manager.revoke_worker(grant.worker_id)
        else:
            useful += task.duration
            if manager:
                decision = manager.complete(grant.work_id, grant.generation,
                                            grant.worker_id, None)
                if not decision.accepted:
                    raise RuntimeError("simulated completion was fenced")
            completed.add(task.candidate_id)
        heapq.heappush(free, worker)
    return Result(True, tuple(t.candidate_id for t in tasks if t.candidate_id in completed),
                  attempts, useful, wasted, serial_total, lease_total, now)
