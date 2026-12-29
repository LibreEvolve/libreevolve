"""A deterministic, in-memory FIFO model for fictional work metadata.

Callers supply nonnegative integer ticks and explicitly expire claims. Expired
claims go to the pending tail in claim order, retaining their capacity slots.
An identifier may be reused after completion; generations continue increasing
so old receipts cannot satisfy the new work. Only the latest completed receipt
per identifier is retained for exact replay, until that identifier is enqueued
again. This metadata model performs no I/O, scheduling or evaluation and makes
no concurrency or atomicity guarantees.
"""

from collections import deque
from dataclasses import dataclass

from libreevolve.tools.lease_contract import Lease, renew_expired, satisfy


def _tick(value: object) -> bool:
    return type(value) is int and value >= 0


def _text(value: object) -> bool:
    return isinstance(value, str) and bool(value) and value == value.strip()


@dataclass(frozen=True)
class _Claim:
    lease: Lease
    issued_at: int


class FictionalQueue:
    """Bound pending and claimed work together; completed work frees a slot."""

    def __init__(self, capacity: int):
        if type(capacity) is not int or capacity <= 0:
            raise ValueError("capacity must be a positive integer")
        self._capacity = capacity
        self._pending: deque[str] = deque()
        self._claimed: dict[str, _Claim] = {}
        self._expired: dict[str, Lease] = {}
        self._completed: dict[str, Lease] = {}
        self._generations: dict[str, int] = {}

    @property
    def capacity(self) -> int:
        return self._capacity

    @property
    def pending(self) -> tuple[str, ...]:
        return tuple(self._pending)

    @property
    def claimed(self) -> tuple[Lease, ...]:
        return tuple(claim.lease for claim in self._claimed.values())

    def enqueue(self, work_id: str) -> None:
        """Append a unique live identifier, or reject without changing state."""
        if not _text(work_id):
            raise ValueError("invalid work identifier")
        if work_id in self._pending or work_id in self._claimed:
            raise ValueError("work is already live")
        if len(self._pending) + len(self._claimed) >= self._capacity:
            raise ValueError("queue is full")
        self._completed.pop(work_id, None)
        self._pending.append(work_id)

    def claim(self, *, now: int, expires_at: int) -> Lease | None:
        """Claim the oldest pending item; expiry must be strictly after now."""
        if not _tick(now) or not _tick(expires_at) or expires_at <= now:
            raise ValueError("invalid claim ticks")
        if not self._pending:
            return None
        work_id = self._pending[0]
        if work_id in self._expired:
            lease = renew_expired(self._expired[work_id], now=now, expires_at=expires_at)
        else:
            lease = Lease(work_id, self._generations.get(work_id, -1) + 1, expires_at)
        self._pending.popleft()
        self._expired.pop(work_id, None)
        self._generations[work_id] = lease.generation
        self._claimed[work_id] = _Claim(lease, issued_at=now)
        return lease

    def expire(self, *, now: int) -> tuple[Lease, ...]:
        """Return claims expiring at or before now to the pending tail."""
        if not _tick(now):
            raise ValueError("invalid tick")
        expired = tuple(
            claim.lease for claim in self._claimed.values() if now >= claim.lease.expires_at
        )
        for lease in expired:
            del self._claimed[lease.work_id]
            self._expired[lease.work_id] = lease
            self._pending.append(lease.work_id)
        return expired

    def complete(self, *, work_id: str, generation: int, receipt_id: str, now: int) -> Lease:
        """Satisfy a claim from issuance until expiry, or replay its exact receipt."""
        if not _text(work_id):
            raise ValueError("invalid work identifier")
        claim = self._claimed.get(work_id)
        lease = claim.lease if claim is not None else self._completed.get(work_id)
        if lease is None:
            raise ValueError("no matching claim")
        if claim is not None and _tick(now) and now < claim.issued_at:
            raise ValueError("receipt predates claim")
        result = satisfy(lease, work_id=work_id, generation=generation,
                         receipt_id=receipt_id, now=now)
        if claim is not None:
            del self._claimed[work_id]
            self._completed[work_id] = result
        return result
