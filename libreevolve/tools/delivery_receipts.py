"""Pure reduction of fictional delivery receipts, independent of transport.

A receipt ID identifies one immutable admission and its cost. Replays are
idempotent; conflicting uses of an ID are rejected rather than chosen by order.
This model does not implement a queue, persistence, or distributed consensus.
"""

from dataclasses import dataclass
from typing import Iterable


@dataclass(frozen=True)
class Receipt:
    receipt_id: str
    candidate: str
    cost: int


@dataclass(frozen=True)
class RecoveryState:
    archive: tuple[tuple[str, str], ...]
    budget_used: int


def reduce_receipts(receipts: Iterable[Receipt]) -> RecoveryState:
    """Return a canonical state, raising ValueError for invalid or conflicting IDs."""
    admitted: dict[str, Receipt] = {}
    for receipt in receipts:
        if (not isinstance(receipt, Receipt)
                or not isinstance(receipt.receipt_id, str) or not receipt.receipt_id
                or not isinstance(receipt.candidate, str) or not receipt.candidate
                or type(receipt.cost) is not int or receipt.cost < 0):
            raise ValueError("invalid receipt")
        prior = admitted.get(receipt.receipt_id)
        if prior is not None and prior != receipt:
            raise ValueError(f"conflicting receipt ID: {receipt.receipt_id}")
        admitted[receipt.receipt_id] = receipt
    return RecoveryState(
        archive=tuple(sorted((r.receipt_id, r.candidate) for r in admitted.values())),
        budget_used=sum(r.cost for r in admitted.values()),
    )
