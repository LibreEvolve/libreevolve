"""In-memory lease transitions for fictional metadata.

The caller owns serialization and atomicity. This is not a worker protocol,
clock, persistence layer, authentication mechanism, or distributed lock.
Ticks and identifiers are supplied by the caller; expiry is exclusive.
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
