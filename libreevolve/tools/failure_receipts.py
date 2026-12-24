"""Pure filtering of fictional, in-memory failure receipts.

This helper has no connection to prompts, candidates, evaluation, or storage.
Receipt identifiers and times are non-negative synthetic integers, not text.
"""

from dataclasses import dataclass
from typing import Iterable


@dataclass(frozen=True)
class FailureReceipt:
    identifier: int
    occurred_at: int
    expires_at: int


def filter_failure_receipts(
    receipts: Iterable[FailureReceipt], *, now: int, limit: int
) -> tuple[FailureReceipt, ...]:
    """Return unexpired receipts newest first, breaking time ties by ID.

    Expiry is exclusive: a receipt expiring at ``now`` is expired. IDs must
    be unique across the entire input, including expired entries. Invalid
    input is rejected before filtering so that ambiguity cannot be hidden by
    expiry or the size limit.
    """
    if type(now) is not int or now < 0 or type(limit) is not int or limit < 0:
        raise ValueError("now and limit must be non-negative integers")
    seen: set[int] = set()
    valid = []
    for receipt in receipts:
        if not isinstance(receipt, FailureReceipt) or any(
            type(value) is not int or value < 0
            for value in (receipt.identifier, receipt.occurred_at, receipt.expires_at)
        ):
            raise ValueError("receipt fields must be non-negative integers")
        if receipt.expires_at <= receipt.occurred_at or receipt.occurred_at > now:
            raise ValueError("invalid receipt lifetime")
        if receipt.identifier in seen:
            raise ValueError("duplicate receipt identifier")
        seen.add(receipt.identifier)
        if receipt.expires_at > now:
            valid.append(receipt)
    return tuple(sorted(valid, key=lambda r: (-r.occurred_at, r.identifier))[:limit])
