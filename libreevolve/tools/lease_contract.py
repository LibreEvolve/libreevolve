"""In-memory lease transitions for evaluation work items.

The caller owns serialization and atomicity. This module is only the pure
transition table: :mod:`libreevolve.core.worker_pool` drives it with a
monotonic clock, heartbeats and real worker processes. It is not a clock,
persistence layer, authentication mechanism, or distributed lock. Ticks and
identifiers are supplied by the caller; expiry is exclusive.

Transitions:

* :func:`extend` renews a live lease (a heartbeat) without changing its
  generation; it never shortens the lease.
* :func:`revoke` ends a live lease now, for example when its worker died.
* :func:`renew_expired` starts the next generation once a lease expired.
* :func:`satisfy` records exactly one receipt for the current generation.
"""

from dataclasses import dataclass


@dataclass(frozen=True)
class Lease:
    work_id: str
    generation: int
    expires_at: int
    receipt_id: str | None = None


def _text(value: object) -> bool:
    return isinstance(value, str) and bool(value) and value == value.strip()


def _tick(value: object) -> bool:
    return type(value) is int and value >= 0


def _validate(lease: Lease, now: int) -> None:
    if (not isinstance(lease, Lease) or not _text(lease.work_id)
            or not _tick(lease.generation) or not _tick(lease.expires_at)
            or (lease.receipt_id is not None and not _text(lease.receipt_id))
            or not _tick(now)):
        raise ValueError("invalid lease metadata or tick")


def extend(lease: Lease, *, now: int, expires_at: int) -> Lease:
    """Renew an unexpired, unsatisfied lease in its current generation.

    The new expiry must lie after ``now`` and must not be earlier than the
    current expiry. An expired lease cannot be revived: it must be recovered
    through :func:`renew_expired`, which fences the old generation.
    """
    _validate(lease, now)
    if (lease.receipt_id is not None or now >= lease.expires_at
            or not _tick(expires_at) or expires_at <= now
            or expires_at < lease.expires_at):
        raise ValueError("lease cannot be extended")
    return Lease(lease.work_id, lease.generation, expires_at)


def revoke(lease: Lease, *, now: int) -> Lease:
    """Expire an unsatisfied lease at ``now``; a later receipt is rejected.

    Revoking an already expired lease returns it unchanged.
    """
    _validate(lease, now)
    if lease.receipt_id is not None:
        raise ValueError("lease already satisfied")
    if now >= lease.expires_at:
        return lease
    return Lease(lease.work_id, lease.generation, now)


def renew_expired(lease: Lease, *, now: int, expires_at: int) -> Lease:
    """Create a new generation only after expiry, before satisfaction."""
    _validate(lease, now)
    if (lease.receipt_id is not None or now < lease.expires_at
            or not _tick(expires_at) or expires_at <= now):
        raise ValueError("lease cannot be renewed")
    return Lease(lease.work_id, lease.generation + 1, expires_at)


def satisfy(lease: Lease, *, work_id: str, generation: int,
            receipt_id: str, now: int) -> Lease:
    """Record one receipt for the current unexpired generation.

    An exact replay is idempotent even after expiry. Other receipt IDs and
    stale generations are rejected, including after satisfaction.
    """
    _validate(lease, now)
    if (not _text(work_id) or not _tick(generation) or not _text(receipt_id)
            or work_id != lease.work_id or generation != lease.generation):
        raise ValueError("receipt does not match lease")
    if lease.receipt_id is not None:
        if lease.receipt_id == receipt_id:
            return lease
        raise ValueError("lease already satisfied")
    if now >= lease.expires_at:
        raise ValueError("lease expired")
    return Lease(lease.work_id, lease.generation, lease.expires_at, receipt_id)
