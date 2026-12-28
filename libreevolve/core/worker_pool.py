"""Leased evaluation workers with heartbeats and crash recovery.

Two layers:

* :class:`WorkerLeaseManager` is the single-owner lease table. A worker
  *claims* a work item and receives a lease with a finite TTL, renews it with
  heartbeats, and finishes it with exactly one result. The manager drives the
  pure transitions of :mod:`libreevolve.tools.lease_contract` with an integer
  monotonic clock.
* :class:`ProcessWorkerPool` runs the evaluation callable in real local worker
  processes (``multiprocessing`` *spawn* context on every platform) connected
  by pipes. Each worker heartbeats from a side thread while it evaluates. The
  pool notices dead processes and expired leases and hands both to the manager.

Recovery and accounting rules:

* Every claim is one physical dispatch and counts against
  ``max_dispatches``. The manager never issues a claim past that cap, and
  never past ``max_attempts_per_item`` for one item.
* A lease that expires, or whose worker dies, is recovered exactly once. That
  attempt is charged as an *uncertain* evaluation, because it may have run in
  full. The item is then re-queued if both caps allow another dispatch;
  otherwise it is marked lost with the reason.
* Results and heartbeats carry the work id, the lease generation and the
  worker id. A result for a recovered, expired, superseded or completed lease
  is fenced: it is counted and journalled, never admitted. Each work item is
  admitted at most once, and accepted results get contiguous admission
  sequence numbers starting at zero.
* Invariant (checked by :func:`validate_worker_pool_report`):
  ``physical_dispatches == completed + uncertain_evaluations_charged +
  active_leases``.

Every lease grant, recovery, admission, fence and loss can be appended to a
JSONL journal through :class:`~libreevolve.core.jsonl_writer.JsonlWriter`
(record schema ``libreevolve.worker_lease_event.v1``).

Boundaries, stated plainly:

* Workers are local processes on one host. This is not a remote or
  multi-host transport, a consensus protocol or a security sandbox; lease
  generations fence stale messages, they do not authenticate workers.
* The lease table lives in the owning process. If that process crashes, the
  journal records what happened but this module does not resume from it;
  controller crash-resume is the controller checkpoint's job.
* Recovered attempts are charged as uncertain, not refunded: a crashed
  worker may have consumed its full evaluation before dying.
* A worker whose lease expired is killed by default (``kill_on_expiry``).
  With ``kill_on_expiry=False`` it keeps its slot until it reports, and its
  late result is fenced.
"""

from __future__ import annotations

from collections import deque
from collections.abc import Callable, Mapping
from dataclasses import dataclass
import math
import multiprocessing
from multiprocessing.connection import Connection, wait
from pathlib import Path
import re
import threading
import time
from typing import TYPE_CHECKING, Any

from libreevolve.tools.lease_contract import (
    Lease,
    extend,
    renew_expired,
    revoke,
    satisfy,
)

if TYPE_CHECKING:
    from libreevolve.core.jsonl_writer import JsonlWriter


WORKER_LEASE_EVENT_SCHEMA = "libreevolve.worker_lease_event.v1"
WORKER_POOL_REPORT_SCHEMA = "libreevolve.worker_lease_pool_report.v1"

STATE_PENDING = "pending"
STATE_LEASED = "leased"
STATE_COMPLETED = "completed"
STATE_LOST = "lost"

STATUS_EVALUATED = "evaluated"
STATUS_FAILED = "failed"
RESULT_STATUSES = frozenset({STATUS_EVALUATED, STATUS_FAILED})

RECOVERY_LEASE_EXPIRED = "lease_expired"
RECOVERY_WORKER_DEAD = "worker_dead"
OUTCOME_REQUEUED = "requeued"
OUTCOME_LOST = "lost"
LOST_MAX_ATTEMPTS = "max_attempts_exhausted"
LOST_DISPATCH_BUDGET = "dispatch_budget_exhausted"

FENCE_UNKNOWN_WORK = "unknown_work"
FENCE_ALREADY_COMPLETED = "already_completed"
FENCE_ITEM_LOST = "item_lost"
FENCE_NOT_LEASED = "not_leased"
FENCE_STALE_GENERATION = "stale_generation"
FENCE_WRONG_WORKER = "wrong_worker"
FENCE_LEASE_EXPIRED = "lease_expired"

EVENT_LEASE_GRANTED = "lease_granted"
EVENT_LEASE_RECOVERED = "lease_recovered"
EVENT_RESULT_ADMITTED = "result_admitted"
EVENT_RESULT_FENCED = "result_fenced"
EVENT_WORK_LOST = "work_lost"

MAX_WORKERS = 64
MAX_WORK_ITEMS = 100_000
_NS = 1_000_000_000
_IDENTIFIER = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}$")

__all__ = [
    "WORKER_LEASE_EVENT_SCHEMA",
    "WORKER_POOL_REPORT_SCHEMA",
    "ActiveLease",
    "CompletionDecision",
    "LeaseGrant",
    "ProcessWorkerPool",
    "RecoveryEvent",
    "WorkerLeaseManager",
    "WorkerPoolExhausted",
    "WorkerTask",
    "validate_worker_pool_report",
]


class WorkerPoolExhausted(RuntimeError):
    """Raised when work remains but no worker can be (re)started."""


def _identifier(name: str, value: object) -> str:
    if not isinstance(value, str) or not _IDENTIFIER.fullmatch(value):
        raise ValueError(f"{name} must match {_IDENTIFIER.pattern}")
    return value


def _new_journal(path: Path) -> JsonlWriter:
    """Reserve a stream before this manager can issue any operation IDs."""
    from libreevolve.core.jsonl_writer import JsonlWriter

    journal = JsonlWriter(path.absolute())
    error = "journal_path must be a fresh path without an existing stream or transaction sidecars"
    # The stream may have been moved while the writer's recovery state remains.
    # Opening that state could replay a previous manager's worker-lease-0.
    index = journal.index_path
    for sidecar in (
        journal.transaction_path, journal.spool_directory, index,
        *(index.with_name(index.name + suffix) for suffix in ("-journal", "-wal", "-shm")),
    ):
        try:
            sidecar.lstat()
        except FileNotFoundError:
            continue
        raise ValueError(error)
    journal.path.parent.mkdir(parents=True, exist_ok=True)
    try:
        # Exclusive creation also arbitrates managers racing before either emits.
        journal.path.touch(exist_ok=False)
    except FileExistsError as exc:
        raise ValueError(error) from exc
    return journal


def _positive_int(name: str, value: object, *, maximum: int | None = None) -> int:
    if type(value) is not int or value < 1 or (maximum is not None and value > maximum):
        bound = f" and <= {maximum}" if maximum is not None else ""
        raise ValueError(f"{name} must be an int >= 1{bound}")
    return value


def _positive_seconds(name: str, value: object) -> float:
    if (isinstance(value, bool) or not isinstance(value, (int, float))
            or not math.isfinite(value) or value <= 0):
        raise ValueError(f"{name} must be a finite number > 0")
    return float(value)


@dataclass(frozen=True)
class WorkerTask:
    """What a worker process receives for one leased attempt."""

    work_id: str
    generation: int
    attempt: int
    payload: Any


@dataclass(frozen=True)
class LeaseGrant:
    work_id: str
    generation: int
    worker_id: str
    attempt: int
    expires_at_ns: int
    payload: Any

    def task(self) -> WorkerTask:
        return WorkerTask(self.work_id, self.generation, self.attempt, self.payload)


@dataclass(frozen=True)
class RecoveryEvent:
    work_id: str
    generation: int
    worker_id: str
    reason: str
    outcome: str
    lost_reason: str | None = None


@dataclass(frozen=True)
class CompletionDecision:
    accepted: bool
    reason: str
    admission_sequence: int | None = None


@dataclass(frozen=True)
class ActiveLease:
    work_id: str
    generation: int
    worker_id: str
    pid: int | None


@dataclass
class _Item:
    work_id: str
    payload: Any
    state: str = STATE_PENDING
    lease: Lease | None = None
    worker_id: str | None = None
    claimed_at_ns: int = 0
    attempts: int = 0
    status: str | None = None
    result: Any = None
    lost_reason: str | None = None


class WorkerLeaseManager:
    """Single-owner lease table with bounded dispatch and exact-once recovery.

    ``clock`` returns integer nanoseconds from a monotonic source.
    ``max_lease_lifetime_seconds`` caps how far heartbeats can extend one
    attempt, so a hung evaluation whose heartbeat thread still runs is
    eventually recovered too.

    Supply a new ``journal_path`` for each manager. Construction exclusively
    creates the empty stream. Existing files, even empty ones, and leftover
    transaction sidecars are rejected. No manager state is restored.
    """

    def __init__(
        self,
        *,
        ttl_seconds: float,
        max_attempts_per_item: int,
        max_dispatches: int,
        max_lease_lifetime_seconds: float | None = None,
        clock: Callable[[], int] = time.monotonic_ns,
        journal_path: str | Path | None = None,
    ) -> None:
        self.ttl_ns = int(_positive_seconds("ttl_seconds", ttl_seconds) * _NS)
        if self.ttl_ns < 1:
            raise ValueError("ttl_seconds is below clock resolution")
        self.max_attempts_per_item = _positive_int(
            "max_attempts_per_item", max_attempts_per_item
        )
        self.max_dispatches = _positive_int("max_dispatches", max_dispatches)
        self.max_lifetime_ns: int | None = None
        if max_lease_lifetime_seconds is not None:
            lifetime = int(
                _positive_seconds("max_lease_lifetime_seconds", max_lease_lifetime_seconds)
                * _NS
            )
            if lifetime < self.ttl_ns:
                raise ValueError("max_lease_lifetime_seconds must be >= ttl_seconds")
            self.max_lifetime_ns = lifetime
        if not callable(clock):
            raise ValueError("clock must be callable")
        self._clock = clock
        self._lock = threading.RLock()
        self._items: dict[str, _Item] = {}
        self._pending: deque[str] = deque()
        self._events: list[dict[str, Any]] = []
        self._journal = _new_journal(Path(journal_path)) if journal_path is not None else None
        self.physical_dispatches = 0
        self.completed = 0
        self.uncertain_evaluations_charged = 0
        self.lost = 0
        self.fenced_results = 0
        self.fenced_heartbeats = 0
        self.heartbeats_accepted = 0
        self.recoveries = {RECOVERY_LEASE_EXPIRED: 0, RECOVERY_WORKER_DEAD: 0}
        self._admission_sequence = 0

    # ------------------------------------------------------------------ clock

    def _now(self) -> int:
        now = self._clock()
        if type(now) is not int or now < 0:
            raise ValueError("clock must return a non-negative int of nanoseconds")
        return now

    # ----------------------------------------------------------------- events

    def _emit(self, kind: str, **fields: Any) -> None:
        record = {
            "record_schema": WORKER_LEASE_EVENT_SCHEMA,
            "event_index": len(self._events),
            "kind": kind,
            **fields,
        }
        self._events.append(record)
        if self._journal is not None:
            self._journal.append(
                record, operation_id=f"worker-lease-{record['event_index']}"
            )

    @property
    def events(self) -> list[dict[str, Any]]:
        with self._lock:
            return [dict(event) for event in self._events]

    # ------------------------------------------------------------------- work

    def add(self, work_id: str, payload: Any = None) -> None:
        _identifier("work_id", work_id)
        with self._lock:
            if work_id in self._items:
                raise ValueError(f"duplicate work_id {work_id!r}")
            if len(self._items) >= MAX_WORK_ITEMS:
                raise ValueError(f"at most {MAX_WORK_ITEMS} work items")
            self._items[work_id] = _Item(work_id, payload)
            self._pending.append(work_id)
            self._resolve_unschedulable()

    def claim(self, worker_id: str) -> LeaseGrant | None:
        """Lease the next pending item to ``worker_id``, if the caps allow."""
        _identifier("worker_id", worker_id)
        with self._lock:
            if not self._pending or self.physical_dispatches >= self.max_dispatches:
                self._resolve_unschedulable()
                return None
            now = self._now()
            item = self._items[self._pending.popleft()]
            expires_at = now + self.ttl_ns
            if item.lease is None:
                item.lease = Lease(item.work_id, 0, expires_at)
            else:
                item.lease = renew_expired(item.lease, now=max(now, item.lease.expires_at),
                                           expires_at=max(expires_at, item.lease.expires_at + 1))
            item.state = STATE_LEASED
            item.worker_id = worker_id
            item.claimed_at_ns = now
            item.attempts += 1
            self.physical_dispatches += 1
            grant = LeaseGrant(item.work_id, item.lease.generation, worker_id,
                               item.attempts, item.lease.expires_at, item.payload)
            self._emit(EVENT_LEASE_GRANTED, work_id=item.work_id,
                       generation=grant.generation, worker_id=worker_id,
                       attempt=grant.attempt, physical_dispatch=self.physical_dispatches)
            self._resolve_unschedulable()
            return grant

    def heartbeat(self, work_id: str, generation: int, worker_id: str) -> bool:
        """Renew a live lease; return False (fenced) for any stale heartbeat."""
        with self._lock:
            item = self._items.get(work_id)
            reason = self._fence_reason(item, generation, worker_id)
            if reason is not None:
                self.fenced_heartbeats += 1
                return False
            assert item is not None and item.lease is not None
            now = self._now()
            if now >= item.lease.expires_at:
                self.fenced_heartbeats += 1
                return False
            target = now + self.ttl_ns
            if self.max_lifetime_ns is not None:
                target = min(target, item.claimed_at_ns + self.max_lifetime_ns)
            if target > max(now, item.lease.expires_at):
                item.lease = extend(item.lease, now=now, expires_at=target)
            self.heartbeats_accepted += 1
            return True

    def complete(self, work_id: str, generation: int, worker_id: str,
                 result: Any, *, status: str = STATUS_EVALUATED) -> CompletionDecision:
        """Accept exactly one result for the current live lease of an item."""
        if status not in RESULT_STATUSES:
            raise ValueError(f"status must be one of {sorted(RESULT_STATUSES)}")
        with self._lock:
            item = self._items.get(work_id)
            reason = self._fence_reason(item, generation, worker_id)
            if reason is None:
                assert item is not None and item.lease is not None
                now = self._now()
                try:
                    item.lease = satisfy(
                        item.lease, work_id=work_id, generation=generation,
                        receipt_id=f"{worker_id}.g{generation}", now=now,
                    )
                except ValueError:
                    reason = FENCE_LEASE_EXPIRED
            if reason is not None:
                self.fenced_results += 1
                self._emit(EVENT_RESULT_FENCED, work_id=str(work_id)[:128],
                           generation=generation if type(generation) is int else None,
                           worker_id=str(worker_id)[:128], reason=reason)
                return CompletionDecision(False, reason)
            assert item is not None
            item.state = STATE_COMPLETED
            item.status = status
            item.result = result
            self.completed += 1
            sequence = self._admission_sequence
            self._admission_sequence += 1
            self._emit(EVENT_RESULT_ADMITTED, work_id=work_id, generation=generation,
                       worker_id=worker_id, status=status, admission_sequence=sequence)
            return CompletionDecision(True, "accepted", sequence)

    def _fence_reason(self, item: _Item | None, generation: object,
                      worker_id: object) -> str | None:
        if item is None:
            return FENCE_UNKNOWN_WORK
        if item.state == STATE_COMPLETED:
            return FENCE_ALREADY_COMPLETED
        if item.state == STATE_LOST:
            return FENCE_ITEM_LOST
        if item.state != STATE_LEASED or item.lease is None:
            return FENCE_NOT_LEASED
        if type(generation) is not int or generation != item.lease.generation:
            return FENCE_STALE_GENERATION
        if worker_id != item.worker_id:
            return FENCE_WRONG_WORKER
        return None

    # --------------------------------------------------------------- recovery

    def reap_expired(self) -> list[RecoveryEvent]:
        """Recover every leased item whose lease expired, exactly once."""
        with self._lock:
            now = self._now()
            expired = [item for item in self._items.values()
                       if item.state == STATE_LEASED and item.lease is not None
                       and now >= item.lease.expires_at]
            return [self._recover(item, RECOVERY_LEASE_EXPIRED, now) for item in expired]

    def revoke_worker(self, worker_id: str) -> list[RecoveryEvent]:
        """Recover the live lease(s) held by a worker known to be dead."""
        with self._lock:
            now = self._now()
            held = [item for item in self._items.values()
                    if item.state == STATE_LEASED and item.worker_id == worker_id]
            events = []
            for item in held:
                assert item.lease is not None
                item.lease = revoke(item.lease, now=now)
                events.append(self._recover(item, RECOVERY_WORKER_DEAD, now))
            return events

    def _recover(self, item: _Item, reason: str, now: int) -> RecoveryEvent:
        assert item.lease is not None and item.worker_id is not None
        generation = item.lease.generation
        worker_id = item.worker_id
        self.uncertain_evaluations_charged += 1
        self.recoveries[reason] += 1
        item.worker_id = None
        if item.attempts >= self.max_attempts_per_item:
            lost_reason: str | None = LOST_MAX_ATTEMPTS
        elif self.physical_dispatches >= self.max_dispatches:
            lost_reason = LOST_DISPATCH_BUDGET
        else:
            lost_reason = None
        outcome = OUTCOME_REQUEUED if lost_reason is None else OUTCOME_LOST
        self._emit(EVENT_LEASE_RECOVERED, work_id=item.work_id, generation=generation,
                   worker_id=worker_id, reason=reason, outcome=outcome,
                   lost_reason=lost_reason, uncertain_evaluations_charged=
                   self.uncertain_evaluations_charged)
        if lost_reason is None:
            item.state = STATE_PENDING
            self._pending.append(item.work_id)
        else:
            self._mark_lost(item, lost_reason)
        return RecoveryEvent(item.work_id, generation, worker_id, reason, outcome, lost_reason)

    def _mark_lost(self, item: _Item, reason: str) -> None:
        item.state = STATE_LOST
        item.lost_reason = reason
        self.lost += 1
        self._emit(EVENT_WORK_LOST, work_id=item.work_id, reason=reason,
                   attempts=item.attempts)

    def _resolve_unschedulable(self) -> None:
        if self.physical_dispatches < self.max_dispatches:
            return
        while self._pending:
            self._mark_lost(self._items[self._pending.popleft()], LOST_DISPATCH_BUDGET)

    # ---------------------------------------------------------------- queries

    @property
    def done(self) -> bool:
        with self._lock:
            return all(item.state in (STATE_COMPLETED, STATE_LOST)
                       for item in self._items.values())

    @property
    def has_pending(self) -> bool:
        with self._lock:
            return bool(self._pending)

    def active_leases(self) -> dict[str, tuple[int, str]]:
        with self._lock:
            return {item.work_id: (item.lease.generation, item.worker_id)
                    for item in self._items.values()
                    if item.state == STATE_LEASED and item.lease is not None
                    and item.worker_id is not None}

    def next_expiry_ns(self) -> int | None:
        with self._lock:
            expiries = [item.lease.expires_at for item in self._items.values()
                        if item.state == STATE_LEASED and item.lease is not None]
            return min(expiries) if expiries else None

    def results(self) -> dict[str, tuple[str, Any]]:
        with self._lock:
            return {item.work_id: (item.status, item.result)
                    for item in self._items.values() if item.state == STATE_COMPLETED}

    def report(self) -> dict[str, Any]:
        with self._lock:
            states = {STATE_PENDING: 0, STATE_LEASED: 0, STATE_COMPLETED: 0, STATE_LOST: 0}
            for item in self._items.values():
                states[item.state] += 1
            return {
                "schema": WORKER_POOL_REPORT_SCHEMA,
                "work_items": len(self._items),
                "states": states,
                "max_dispatches": self.max_dispatches,
                "max_attempts_per_item": self.max_attempts_per_item,
                "physical_dispatches": self.physical_dispatches,
                "completed": self.completed,
                "uncertain_evaluations_charged": self.uncertain_evaluations_charged,
                "active_leases": states[STATE_LEASED],
                "lost": self.lost,
                "lost_reasons": {item.work_id: item.lost_reason
                                 for item in self._items.values()
                                 if item.state == STATE_LOST},
                "attempts": {item.work_id: item.attempts for item in self._items.values()},
                "recoveries": dict(self.recoveries),
                "fenced_results": self.fenced_results,
                "fenced_heartbeats": self.fenced_heartbeats,
                "heartbeats_accepted": self.heartbeats_accepted,
                "admitted_sequences": self._admission_sequence,
            }


def validate_worker_pool_report(report: Mapping[str, Any]) -> None:
    """Raise ValueError unless the report's accounting invariants hold."""
    if not isinstance(report, Mapping) or report.get("schema") != WORKER_POOL_REPORT_SCHEMA:
        raise ValueError("not a worker lease pool report")
    counters = (
        "work_items", "physical_dispatches", "completed",
        "uncertain_evaluations_charged", "active_leases", "lost",
        "fenced_results", "fenced_heartbeats", "heartbeats_accepted",
        "admitted_sequences",
    )
    for name in counters:
        value = report.get(name)
        if type(value) is not int or value < 0:
            raise ValueError(f"{name} must be a non-negative int")
    for name in ("max_dispatches", "max_attempts_per_item"):
        _positive_int(name, report.get(name))

    states = report.get("states")
    state_names = {STATE_PENDING, STATE_LEASED, STATE_COMPLETED, STATE_LOST}
    if (not isinstance(states, Mapping) or set(states) != state_names
            or any(type(value) is not int or value < 0 for value in states.values())):
        raise ValueError("invalid item states")
    attempts = report.get("attempts")
    if not isinstance(attempts, Mapping):
        raise ValueError("invalid attempts map")
    for work_id, count in attempts.items():
        _identifier("work_id", work_id)
        if type(count) is not int or count < 0:
            raise ValueError("attempt counts must be non-negative ints")
        if count > report["max_attempts_per_item"]:
            raise ValueError("an item exceeded max_attempts_per_item")
    lost_reasons = report.get("lost_reasons")
    if not isinstance(lost_reasons, Mapping):
        raise ValueError("invalid lost reasons map")
    for work_id, reason in lost_reasons.items():
        _identifier("work_id", work_id)
        if work_id not in attempts or reason not in (LOST_MAX_ATTEMPTS, LOST_DISPATCH_BUDGET):
            raise ValueError("invalid lost work or reason")
    recoveries = report.get("recoveries")
    if (not isinstance(recoveries, Mapping)
            or set(recoveries) != {RECOVERY_LEASE_EXPIRED, RECOVERY_WORKER_DEAD}
            or any(type(value) is not int or value < 0 for value in recoveries.values())):
        raise ValueError("invalid recovery counts")

    dispatches = report["physical_dispatches"]
    if dispatches > report["max_dispatches"]:
        raise ValueError("physical dispatches exceed max_dispatches")
    if dispatches != (report["completed"] + report["uncertain_evaluations_charged"]
                      + report["active_leases"]):
        raise ValueError("dispatch accounting does not balance")
    if sum(attempts.values()) != dispatches:
        raise ValueError("attempts do not match physical dispatches")
    if sum(states.values()) != report["work_items"] or len(attempts) != report["work_items"]:
        raise ValueError("work item counts do not match states and attempts")
    if states[STATE_LEASED] != report["active_leases"]:
        raise ValueError("active lease count does not match item states")
    if report["admitted_sequences"] != report["completed"]:
        raise ValueError("admission sequence numbers are not contiguous")
    if states[STATE_COMPLETED] != report["completed"]:
        raise ValueError("completed count does not match item states")
    if states[STATE_LOST] != report["lost"] or len(lost_reasons) != report["lost"]:
        raise ValueError("lost count does not match item states and reasons")
    if sum(recoveries.values()) != report["uncertain_evaluations_charged"]:
        raise ValueError("recoveries do not match uncertain charges")


# ------------------------------------------------------------------ processes


def _worker_main(conn: Connection, evaluate: Callable[[WorkerTask], Any],
                 heartbeat_interval: float) -> None:
    """Worker process loop: evaluate one task at a time, heartbeating."""
    send_lock = threading.Lock()

    def send(message: tuple) -> None:
        with send_lock:
            conn.send(message)

    send(("ready",))
    while True:
        try:
            message = conn.recv()
        except (EOFError, OSError):
            return
        if not isinstance(message, tuple) or not message or message[0] != "task":
            return
        task: WorkerTask = message[1]
        stop = threading.Event()

        def beat(task: WorkerTask = task, stop: threading.Event = stop) -> None:
            while not stop.wait(heartbeat_interval):
                try:
                    send(("heartbeat", task.work_id, task.generation))
                except (OSError, ValueError):
                    return

        beater = threading.Thread(target=beat, name="lease-heartbeat", daemon=True)
        beater.start()
        try:
            outcome: tuple = ("result", task.work_id, task.generation,
                              STATUS_EVALUATED, evaluate(task))
        except Exception as exc:  # an evaluation failure is a failed result
            outcome = ("result", task.work_id, task.generation, STATUS_FAILED,
                       f"{type(exc).__name__}: {exc}"[:2000])
        finally:
            stop.set()
            beater.join()
        try:
            send(outcome)
        except (OSError, ValueError):
            return


@dataclass
class _WorkerHandle:
    worker_id: str
    process: Any
    conn: Connection
    ready: bool = False
    busy: tuple[str, int] | None = None


class ProcessWorkerPool:
    """Run leased evaluations in local worker processes with crash recovery.

    ``evaluate`` receives a :class:`WorkerTask` in the worker process and
    must be picklable (a module-level function). Its return value must be
    picklable; an exception becomes a ``failed`` result. ``on_admit`` is
    called in this process exactly once per accepted result with
    ``(work_id, status, result, admission_sequence)``.
    """

    def __init__(
        self,
        evaluate: Callable[[WorkerTask], Any],
        *,
        manager: WorkerLeaseManager,
        workers: int,
        heartbeat_interval_seconds: float,
        kill_on_expiry: bool = True,
        max_respawns: int | None = None,
        on_admit: Callable[[str, str, Any, int], None] | None = None,
        start_method: str = "spawn",
    ) -> None:
        if not callable(evaluate):
            raise ValueError("evaluate must be callable")
        if not isinstance(manager, WorkerLeaseManager):
            raise ValueError("manager must be a WorkerLeaseManager")
        self.workers = _positive_int("workers", workers, maximum=MAX_WORKERS)
        interval = _positive_seconds("heartbeat_interval_seconds", heartbeat_interval_seconds)
        if interval * _NS * 2 > manager.ttl_ns:
            raise ValueError("heartbeat interval must be at most half the lease TTL")
        if max_respawns is None:
            max_respawns = manager.max_dispatches
        if type(max_respawns) is not int or max_respawns < 0:
            raise ValueError("max_respawns must be an int >= 0")
        self._evaluate = evaluate
        self.manager = manager
        self.heartbeat_interval = interval
        self.kill_on_expiry = bool(kill_on_expiry)
        self.max_respawns = max_respawns
        self.respawns = 0
        self.worker_deaths = 0
        self.killed_on_expiry = 0
        self._on_admit = on_admit
        self._ctx = multiprocessing.get_context(start_method)
        self._handles: dict[str, _WorkerHandle] = {}
        self._incarnations = 0
        self._started = False
        self._closed = False

    # -------------------------------------------------------------- lifecycle

    def __enter__(self) -> "ProcessWorkerPool":
        self.start()
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.close()

    def start(self) -> None:
        if self._started:
            return
        self._started = True
        for _ in range(self.workers):
            self._spawn()

    def _spawn(self) -> None:
        worker_id = f"worker-{self._incarnations}"
        self._incarnations += 1
        parent_conn, child_conn = self._ctx.Pipe(duplex=True)
        process = self._ctx.Process(
            target=_worker_main,
            args=(child_conn, self._evaluate, self.heartbeat_interval),
            name=f"libreevolve-{worker_id}",
            daemon=True,
        )
        process.start()
        child_conn.close()
        self._handles[worker_id] = _WorkerHandle(worker_id, process, parent_conn)

    def close(self, *, join_timeout: float = 5.0) -> None:
        if self._closed:
            return
        self._closed = True
        for handle in list(self._handles.values()):
            try:
                handle.conn.send(("stop",))
            except (OSError, ValueError):
                pass
        deadline = time.monotonic() + join_timeout
        for handle in list(self._handles.values()):
            handle.process.join(max(0.0, deadline - time.monotonic()))
            if handle.process.is_alive():
                handle.process.kill()
                handle.process.join(1.0)
            handle.conn.close()
        self._handles.clear()

    # ---------------------------------------------------------------- queries

    def active_leases(self) -> dict[str, ActiveLease]:
        pids = {wid: h.process.pid for wid, h in self._handles.items()}
        return {work_id: ActiveLease(work_id, generation, worker_id, pids.get(worker_id))
                for work_id, (generation, worker_id) in self.manager.active_leases().items()}

    def worker_pids(self) -> dict[str, int | None]:
        return {wid: h.process.pid for wid, h in self._handles.items()}

    def report(self) -> dict[str, Any]:
        report = self.manager.report()
        report["process_pool"] = {
            "workers": self.workers,
            "respawns": self.respawns,
            "worker_deaths": self.worker_deaths,
            "killed_on_expiry": self.killed_on_expiry,
            "kill_on_expiry": self.kill_on_expiry,
            "start_method": self._ctx.get_start_method(),
        }
        return report

    # ------------------------------------------------------------------- loop

    def run(self, *, timeout_seconds: float) -> dict[str, Any]:
        """Poll until every work item is completed or lost; return the report."""
        deadline = time.monotonic() + _positive_seconds("timeout_seconds", timeout_seconds)
        self.start()
        while not self.manager.done:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError("worker pool did not finish before the timeout")
            self.poll(min(remaining, 0.05))
        return self.report()

    def poll(self, timeout: float) -> None:
        """One step: dispatch, read messages, detect deaths, reap expiries."""
        if self._closed:
            raise RuntimeError("worker pool is closed")
        self.start()
        self._dispatch()
        waitables: list[Any] = []
        for handle in self._handles.values():
            waitables.append(handle.conn)
            waitables.append(handle.process.sentinel)
        wait_for = max(0.0, timeout)
        next_expiry = self.manager.next_expiry_ns()
        if next_expiry is not None:
            wait_for = min(wait_for, max(0.0, (next_expiry - time.monotonic_ns()) / _NS))
        if waitables:
            wait(waitables, timeout=wait_for)
        for handle in list(self._handles.values()):
            self._drain(handle)
        for handle in list(self._handles.values()):
            if not handle.process.is_alive():
                self._on_death(handle)
        for event in self.manager.reap_expired():
            self._on_expired(event)
        self._replace_dead_workers()
        self._dispatch()

    def _dispatch(self) -> None:
        for handle in list(self._handles.values()):
            if not handle.ready or handle.busy is not None:
                continue
            grant = self.manager.claim(handle.worker_id)
            if grant is None:
                return
            handle.busy = (grant.work_id, grant.generation)
            try:
                handle.conn.send(("task", grant.task()))
            except (OSError, ValueError):
                self._on_death(handle)

    def _drain(self, handle: _WorkerHandle) -> None:
        while handle.worker_id in self._handles:
            try:
                if not handle.conn.poll():
                    return
                message = handle.conn.recv()
            except (EOFError, OSError):
                self._on_death(handle)
                return
            self._handle_message(handle, message)

    def _handle_message(self, handle: _WorkerHandle, message: object) -> None:
        if not isinstance(message, tuple) or not message:
            return
        kind = message[0]
        if kind == "ready":
            handle.ready = True
        elif kind == "heartbeat" and len(message) == 3:
            self.manager.heartbeat(message[1], message[2], handle.worker_id)
        elif kind == "result" and len(message) == 5:
            _, work_id, generation, status, result = message
            if handle.busy == (work_id, generation):
                handle.busy = None
            decision = self.manager.complete(work_id, generation, handle.worker_id,
                                             result, status=status)
            if decision.accepted and self._on_admit is not None:
                assert decision.admission_sequence is not None
                self._on_admit(work_id, status, result, decision.admission_sequence)

    def _on_death(self, handle: _WorkerHandle) -> None:
        if self._handles.pop(handle.worker_id, None) is None:
            return
        self.worker_deaths += 1
        # A result written just before the process died is still valid if its
        # lease is live, so read whatever the pipe already holds first.
        while True:
            try:
                if not handle.conn.poll():
                    break
                message = handle.conn.recv()
            except (EOFError, OSError):
                break
            self._handle_message(handle, message)
        self.manager.revoke_worker(handle.worker_id)
        if handle.process.is_alive():
            handle.process.kill()
        handle.process.join(1.0)
        handle.conn.close()

    def _on_expired(self, event: RecoveryEvent) -> None:
        handle = self._handles.get(event.worker_id)
        if handle is None or handle.busy != (event.work_id, event.generation):
            return
        if self.kill_on_expiry:
            self.killed_on_expiry += 1
            if handle.process.is_alive():
                handle.process.kill()
            self._on_death(handle)

    def _replace_dead_workers(self) -> None:
        if self.manager.done:
            return
        while len(self._handles) < self.workers and self.manager.has_pending:
            if self.respawns >= self.max_respawns:
                if not self._handles:
                    raise WorkerPoolExhausted(
                        "work remains but the respawn budget is exhausted"
                    )
                return
            self.respawns += 1
            self._spawn()
